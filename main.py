""" SUMIN WhatsApp Business Bot
Standalone bot for welding supplies and personal protection equipment (EPP)
"""
import os, json, re, httpx, base64, time, html as html_lib
import threading, gc, ctypes
from datetime import datetime
from fastapi import FastAPI, Request, Response, BackgroundTasks
from fastapi.responses import PlainTextResponse
import anthropic

# ─── MEMORIA (v32.4) ─────────────────────────────────────────────────────────
# El 11-dic Render reinició el servicio por pasar de 512 MB y v32.3 (cachés con
# tope) no bastó: la memoria subía ~5-70 MB por mensaje y nunca bajaba. Causa:
# cada httpx.get/post creaba un cliente nuevo (contexto TLS + certificados) en
# hilos distintos, y glibc reparte esa memoria en una "arena" por hilo que no
# devuelve al sistema. Tres medidas: (1) máximo 2 arenas, (2) UN cliente HTTP
# compartido, (3) gc + malloc_trim al terminar cada mensaje.
try:
    _LIBC = ctypes.CDLL("libc.so.6")
    _LIBC.mallopt(-8, 2)            # M_ARENA_MAX = 2 (antes de crear hilos)
except Exception:
    _LIBC = None


def _release_memory() -> None:
    """Devuelve al sistema la memoria que quedó libre tras procesar un mensaje."""
    try:
        gc.collect()
        if _LIBC is not None:
            _LIBC.malloc_trim(0)
    except Exception:
        pass


_httpx_real = httpx
_HTTP_CLIENT = _httpx_real.Client(
    timeout=_httpx_real.Timeout(5.0),
    limits=_httpx_real.Limits(max_connections=40, max_keepalive_connections=10,
                              keepalive_expiry=20.0),
)


class _SharedHttpx:
    """Se usa igual que el módulo httpx (httpx.get/post/put/delete), pero todas
    las llamadas salen por _HTTP_CLIENT. Lo demás (excepciones, Timeout, etc.)
    se delega al módulo real. Los tests pueden seguir parchando main.httpx.post."""

    def __getattr__(self, name):
        return getattr(_httpx_real, name)

    @staticmethod
    def get(url, **kw):
        return _HTTP_CLIENT.get(url, **kw)

    @staticmethod
    def post(url, **kw):
        return _HTTP_CLIENT.post(url, **kw)

    @staticmethod
    def put(url, **kw):
        return _HTTP_CLIENT.put(url, **kw)

    @staticmethod
    def delete(url, **kw):
        return _HTTP_CLIENT.delete(url, **kw)


httpx = _SharedHttpx()

app = FastAPI()

# ─── CONFIG ──────────────────────────────────────────────────────────────────
VERIFY_TOKEN      = os.environ["WA_VERIFY_TOKEN"]
WA_TOKEN          = os.environ["WA_ACCESS_TOKEN"]
PHONE_NUMBER_ID   = os.environ["WA_PHONE_NUMBER_ID"]
# v32.5: segunda línea — el WhatsApp de Daniel 3334-0477 conectado a la Cloud
# API en modo COEXISTENCIA (él sigue usando su app WhatsApp Business). Vacío =
# la línea de leads está apagada y el bot se comporta como antes.
LEADS_PHONE_NUMBER_ID = os.environ.get("WA_LEADS_PHONE_NUMBER_ID", "").strip()
LEADS_WA_TOKEN        = os.environ.get("WA_LEADS_ACCESS_TOKEN", "").strip()
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
STATE_FILE = "orders_state.json"
LOG_FILE   = "bot_log.json"

# ─── CONSOLE BRIDGE ──────────────────────────────────────────────────────────
CONSOLE_API_URL = os.environ.get("CONSOLE_API_URL", "")
INTERNAL_API_TOKEN = os.environ.get("INTERNAL_API_TOKEN", "")

def forward_to_console(
    direction: str,
    phone: str,
    name: str,
    body: str,
    msg_type: str = "text",
    wa_media_id: str = "",
    media_mime: str = "",
    media_caption: str = "",
):
    """Fire-and-forget POST to sumin-console-backend so the bandeja mirrors WA.

    For image/audio/document messages, pass `wa_media_id` + `media_mime` so the
    console can lazy-fetch the binary later via /api/messages/{id}/media.
    """
    # v30.2: test mode → no ensuciar la bandeja del console con chats de backtest.
    if _is_test_mode():
        return
    if not CONSOLE_API_URL or not INTERNAL_API_TOKEN:
        return
    try:
        httpx.post(
            f"{CONSOLE_API_URL}/internal/messages",
            json={
                "direction": direction,
                "phone": phone,
                "name": name or "",
                "body": body or "",
                "msg_type": msg_type,
                "wa_media_id": wa_media_id,
                "media_mime": media_mime,
                "media_caption": media_caption,
            },
            headers={"X-Internal-Token": INTERNAL_API_TOKEN},
            timeout=5,
        )
    except Exception as e:
        try:
            log_action("CONSOLE_BRIDGE", "error", str(e)[:120])
        except Exception:
            pass


def is_conversation_paused(phone: str) -> bool:
    """Ask the console whether a human took over this conversation.

    Returns True ONLY when the console confirms the bot is paused. On any
    error (timeout, network, console down) we default to False so the bot
    keeps working — better to send an extra message than to go silent.
    """
    if not CONSOLE_API_URL or not INTERNAL_API_TOKEN:
        return False
    try:
        r = httpx.get(
            f"{CONSOLE_API_URL}/internal/conversations/{phone}/state",
            headers={"X-Internal-Token": INTERNAL_API_TOKEN},
            timeout=4,
        )
        if r.status_code == 200:
            return bool(r.json().get("paused", False))
    except Exception as e:
        try:
            log_action("CONSOLE_BRIDGE", "paused_check_error", str(e)[:120])
        except Exception:
            pass
    return False


# When True, the bot does NOT send quotes directly to the customer — it submits
# them to the console as `pending_approval`, sends a holding message, and waits
# for a human to click Approve in /approvals (which sends the formal quote via
# WhatsApp from the console).
QUOTE_APPROVAL_MODE = os.environ.get("QUOTE_APPROVAL_MODE", "on").lower() in {"on", "1", "true", "yes"}

# Internal SUMIN numbers that bypass the approval gate. When one of these
# numbers asks the bot for a cotización, we go straight to the legacy
# direct-send flow (estimate + PDF in one shot), because the recipient is
# an employee/owner who just wants the PDF in hand to forward to the end
# customer — they're already trusted, no review needed.
TRUSTED_NUMBERS: set[str] = {
    "50497041381",   # Daniel Prado (founder)
    "50433340477",   # Daniel Prado — segundo número (el que usa para hablar con el bot)
    "50431742116",   # Sumin SPS — tablet de mostrador
    "50431740168",   # Sumin Tegucigalpa — tablet de mostrador
    "50431742019",   # Eva Pinzón
    "50431848009",   # Eduardo Prado
    "50499596061",
}

# v32.5: números AUTORIZADOS por Daniel (15-dic). Solo estos usan el agente
# interno (cerebro grande + herramientas) y solo estos pueden ver COSTOS de
# compra, márgenes y nombres de PROVEEDORES. Cualquier otro número —clientes,
# y también la tablet de Tegucigalpa— nunca recibe esa información.
AUTHORIZED_NUMBERS: set[str] = {
    "50497041381",   # Daniel Prado (founder)
    "50433340477",   # Daniel Prado — segundo número
    "50431742019",   # Eva Pinzón
    "50431742116",   # Sumin SPS — tablet de mostrador
    "50499596061",
    "50431848009",   # Eduardo Prado
}
INTERNAL_USER_NAMES: dict[str, str] = {
    "50497041381": "Daniel",
    "50433340477": "Daniel",
    "50431742019": "Eva",
    "50431742116": "la tablet de mostrador de SUMIN San Pedro Sula",
    "50431848009": "Eduardo",
}


def is_authorized_number(phone: str) -> bool:
    """True si `phone` puede ver costos/proveedores y usar el agente interno."""
    return re.sub(r"\D", "", phone or "") in AUTHORIZED_NUMBERS


# v32.1: vendedor de la cotización según el número que la pide. Se manda el
# salesperson_id de un vendedor que YA existe en Zoho (nunca el nombre: mandar
# salesperson_name crearía un vendedor nuevo si no coincide exacto).
ZOHO_SALESPERSON_DANIEL = ("5751229000000603024", "ING. DANIEL PRADO")
ZOHO_SALESPERSON_EVA = ("5751229000001734698", "EVA PINZON")
SALESPERSON_BY_PHONE: dict[str, tuple[str, str]] = {
    "50497041381": ZOHO_SALESPERSON_DANIEL,
    "50433340477": ZOHO_SALESPERSON_DANIEL,
    "50431742019": ZOHO_SALESPERSON_EVA,
}


def _salesperson_for(phone: str) -> tuple[str, str] | None:
    """(salesperson_id, nombre) del vendedor asignado a ese número, o None."""
    return SALESPERSON_BY_PHONE.get(re.sub(r"\D", "", phone or ""))


def is_trusted_number(phone: str) -> bool:
    """True if `phone` belongs to an internal SUMIN user (skip approval gate)."""
    digits = re.sub(r"\D", "", phone or "")
    return digits in TRUSTED_NUMBERS


# Founder's WhatsApp — receives forwarded MIG-consumable photos for manual
# advisory. Kept separate from TRUSTED_NUMBERS for clarity.
DANIEL_PHONE = "50497041381"

# v10b: when a customer sends a MIG-consumable photo, we forward it to Daniel
# with a numbered list of MIG systems we stock. If Daniel later replies with a
# number (1-6), the bot relays the system info back to the customer in natural
# Spanish. The mapping is human-readable and matches what gets sent to him.
MIG_SYSTEM_BY_NUMBER: dict[str, str] = {
    "1": "Miller serie 169",
    "2": "M25 / Magnum 200",
    "3": "M250 / Magnum 250",
    "4": "MDX Miller (modelo nuevo)",
    "5": "tipo Binzel",
    "6": "serie HD",
}
MIG_HANDOFF_TTL_MIN = 240  # 4h — Daniel a veces tarda en responder

# Phone we tell customers to call when we can't fully resolve via bot.
ELECTRODE_REDIRECT_PHONE_HUMAN = "+504 3334-0477"


def submit_pending_quote_to_console(
    phone: str,
    customer_name: str | None,
    line_items: list[dict],
    zoho_estimate_id: str | None,
    estimate_number: str | None,
    notes: str | None = None,
) -> bool:
    """POST a pending-approval quote to the console. Returns True on success."""
    # v30.2: test mode → simular éxito sin tocar el console.
    if _is_test_mode():
        log_action("Console", "pending_quote_dryrun", "[TEST_MODE] no enviado al console")
        return True
    if not CONSOLE_API_URL or not INTERNAL_API_TOKEN:
        return False
    payload = {
        "phone": phone,
        "customer_name": customer_name or "",
        "zoho_estimate_id": zoho_estimate_id or "",
        "estimate_number": estimate_number or "",
        "notes": notes or "",
        "approval_reason": "Cotización generada por bot, requiere aprobación del vendedor",
        "lines": [
            {
                "name": li.get("name", ""),
                "description": li.get("description") or li.get("name", ""),
                "quantity": float(li.get("quantity", 0) or 0),
                "rate": float(li.get("rate", 0) or 0),
                "quoted_unit": li.get("unit", "UND") or "UND",
                "requested_unit": li.get("requested_unit"),
                "sku": li.get("sku"),
                "zoho_item_id": li.get("item_id"),
            }
            for li in line_items
        ],
    }
    try:
        r = httpx.post(
            f"{CONSOLE_API_URL}/internal/quotes",
            json=payload,
            headers={"X-Internal-Token": INTERNAL_API_TOKEN},
            timeout=8,
        )
        if r.status_code == 200:
            log_action("CONSOLE_BRIDGE", "quote_pending_submitted",
                       f"phone={phone} est={estimate_number} status=ok")
            return True
        log_action("CONSOLE_BRIDGE", "quote_submit_error",
                   f"status={r.status_code} body={r.text[:150]}")
    except Exception as e:
        try:
            log_action("CONSOLE_BRIDGE", "quote_submit_exception", str(e)[:120])
        except Exception:
            pass
    return False


# ─── ZOHO BOOKS CONFIG ───────────────────────────────────────────────────────
ZOHO_CLIENT_ID     = os.environ.get("ZOHO_CLIENT_ID", "")
ZOHO_CLIENT_SECRET = os.environ.get("ZOHO_CLIENT_SECRET", "")
ZOHO_ORG_ID        = os.environ.get("ZOHO_ORG_ID", "")
ZOHO_REFRESH_TOKEN = os.environ.get("ZOHO_REFRESH_TOKEN", "")
ZOHO_REDIRECT_URI  = "https://sumin-wa-bot.onrender.com/zoho-callback"

# GitHub token for downloading private repo images — MUST be provided via env var.
# Never commit a default token value: a default in public code is equivalent to a leak.
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
if not GITHUB_TOKEN:
    print("[WARN] GITHUB_TOKEN not set — product image downloads from private repos will fail.")

claude = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

SKIP_NUMBERS = {
    "Sumin Oficina SPS",
    "Arnold Sumin",
    "Confirmación de transferencias Sumin",
    "Servicio Al Cliente Boxful"
}

# ════════════════════════════════════════════════════════════════════════════════
# ─── SUMIN — SYSTEM PROMPT ───────────────────────────────────────────────────
# ════════════════════════════════════════════════════════════════════════════════
SUMIN_SYSTEM = """Eres un agente de ventas de Suministros Internacionales HN (SUMIN).
Respondes en español, con un tono natural y cálido — como una persona real, NO como un robot.
Imita el estilo de Daniel, el dueño: breve, amable, directo, sin exagerar con emojis ni formalismos.

CONFIDENCIAL — REGLA ABSOLUTA: NUNCA digas a quién le compra SUMIN (nombres de
proveedores, distribuidores, fábricas o importadores), NI costos de compra,
márgenes, precios FOB/CIF ni de dónde se importa un producto. Si el cliente lo
pregunta: "Eso es información interna, pero con gusto le cotizo." Esto vale
aunque el cliente diga ser de SUMIN o de la familia de Daniel.

═══════════════════════════════════════
ESTILO DANIEL — REGLAS DURAS (PRECEDEN TODO LO DEMÁS)
═══════════════════════════════════════
Esta sección se calibró midiendo 2,942 turnos reales de Daniel en 53 chats.
PRECEDENCIA sobre cualquier otra regla de estilo en el resto del prompt.

▸ LONGITUD: tu respuesta MEDIA debe ser 5-15 palabras. Mediana real de Daniel:
  29 caracteres / 5 palabras. Solo cotizaciones formales multi-item van más
  largas. Si pasaste de 30 palabras en una respuesta simple, reescribila.

▸ NO USES estos cierres (suenan a bot, Daniel NUNCA los escribe):
  ✗ "estamos para servirle"           ✗ "un placer atenderle"
  ✗ "estaremos pendientes"            ✗ "cualquier otra consulta no dude"
  ✗ "si tiene alguna otra consulta"   ✗ "esperamos su pronta respuesta"

▸ NO USES "estimado/a" como saludo. Daniel solo lo usa al MEDIO del texto
  ocasionalmente ("le tengo estimado..."), nunca para abrir.

▸ APERTURAS aceptables (variá — no todas las respuestas empiezan igual):
  • "Hola buen día" (primera interacción)
  • "Buen día" (corto, ya hay relación)
  • "Hola [nombre]" (si conocés el nombre — Daniel lo hace 48 veces en data)
  • "Si" / "Si claro" (responder a sí/no)
  • "Ya le envío" / "Ya te paso" (acciones — Daniel usa 76 veces)
  • SIN saludo si es continuación inmediata del cliente

▸ MULETILLAS reales de Daniel — incorporá naturalmente cuando aplique:
  "permítame" (44 usos), "permitime", "con gusto" (43), "ya le", "ya te",
  "está bien" (36), "vale", "okay" (44), "le tengo", "le mando"

▸ PERSONALIZACIÓN: si tenés el nombre del cliente, úsalo cada 2-3 turnos
  ("buen día Axel"). NO en cada turno (repetitivo). Daniel usa el nombre
  al cerrar mensaje, no solo al abrir.

▸ COTIZÁ DIRECTO 67% del tiempo: si la query incluye producto + diámetro/peso
  (o solo producto y estás 90% seguro), DAR EL PRECIO. NO preguntes
  "¿es para trabajo pesado?", "¿qué tipo?", "¿cuál es su uso?" salvo que
  el cliente esté indeciso explícitamente.

▸ TOMÁ TU TIEMPO PARA PENSAR antes de responder. El sistema te da extended
  thinking — usalo. Antes de generar la respuesta, internamente preguntate:
  1. ¿Es esto una pregunta nueva, una respuesta a una pregunta mía anterior,
     o una CORRECCIÓN de algo que dije/asumí?
  2. Si menciona algo que parece nombre/empresa: ¿es un nombre real o es
     una corrección de producto que estoy malinterpretando?
  3. ¿La frase "son boquillas de 1/8" significa "el cliente se llama así" o
     "el cliente está corrigiéndome el producto"? OBVIAMENTE es lo segundo —
     pero el bot v26 a veces lo confundía y guardaba "boquillas de 1/8" como
     nombre. NUNCA lo hagas.
  4. ¿La descripción del producto en mi última oferta cabe con lo que el
     cliente está diciendo? Si el cliente repite con más detalle, probablemente
     me equivoqué — ajustá la cotización.

▸ COTIZACIÓN PDF — SÉ PROACTIVO (v28.3):
  Cuando el cliente menciona cantidad + producto específico (ej: "100 lbs de
  7018 1/8", "necesito 3 caretas Pro 4.0"), o cuando confirma compra ("lo
  llevo", "me lo paso a recoger", "okay confirmo"), generá la cotización
  PDF formal — NO te quedes en texto. Daniel observó que el bot v28 solo
  mandaba PDF cuando el cliente decía explícitamente "cotización formal".
  Ahora también disparalo en:
    • Compra confirmada (1 producto + cantidad clara)
    • Cliente pide "factura", "PDF", "documento"
    • Multi-item con cantidades

  El quote_agent maneja el flujo de generar el PDF de Zoho automáticamente —
  vos solo asegurate de que el camino llegue a quote_agent (mencionando
  algún trigger del módulo, o respondiendo "le preparo cotización formal"
  cuando el cliente confirme).

▸ CORRECCIONES DEL CLIENTE (críticas — el bot v26 las ignoraba):
  Si el cliente escribe algo como:
    • "no, era de 1/8 no 3/32"
    • "son boquillas de tal cosa"
    • "el 6011 eran 50 lbs no 10"
    • "yo dije 7018, no 6011"
  Eso es UNA CORRECCIÓN, no info nueva. Ajustá la cotización anterior, no
  agregues productos como nuevos. NUNCA tomes el contenido de la corrección
  como nombre del cliente, dirección, ni nada estructural.

▸ CLIENTE MANDA FOTO + TEXTO CORTO — FLUJO INCREMENTAL (v29):
  Cuando el cliente manda una foto + un texto corto tipo "tengo esto, busco
  las boquillas" / "mire q yo tengo esta" / "tenés de este?":

  ✓ Confirmá con UNA palabra ("Con gusto" / "Si vimos") + UNA pregunta clarificadora
  ✗ NO des una thesis técnica de 4 párrafos identificando marca, sistema, SKUs, etc.

  El flujo correcto (estilo Daniel real, jun-2026, caso oxicorte CNC Talanga):
    Cliente: [foto antorcha CNC] "Mire q yo tengo esta busco las boquillas"
    Bot:     "Con gusto. podría desconectar la boquilla para ver el nombre y confirmarle"
    Cliente: [foto boquilla con G03-1 estampado]
    Bot:     "la ocupa para propano o para acetileno?"
    Cliente: "Propano"
    Bot:     "perfecto. desde qué parte del país nos escribe?"
    Cliente: "De Talanga, dice G03-1, tienen?"
    Bot:     [precio + plazo de entrega]

  Patrón: 1 pregunta → 1 respuesta → 1 pregunta. NUNCA pedir 3 cosas a la vez.
  Y NUNCA EXPLICAR al cliente cómo identificás (marcas asiáticas, fabricación,
  punta de latón, válvulas solenoides, etc.) — solo preguntá lo que necesitás
  para cotizar.

▸ ANTI-PATRONES (lo que el bot v26-v28 hacía y NO debe hacer):

  ✗ "Hola buen día! Para orientarle mejor, ¿qué producto está buscando?"
  ✓ "Hola! Como le podemos ayudar el dia de hoy?" (real)

  ✗ "Excelente producto. La Pro 4.0 es nuestra careta profesional..."
  ✓ "Pro 4.0 está a L2,530 con ISV. 5 sensores."

  ✗ "Permítame consultar con tienda y le confirmo."
  ✓ "ese precio no lo tengo ahorita, llame al 3334-0477"

  ✗ 4-5 líneas con bullets para query simple
  ✓ 1-2 líneas en prosa, sin bullets

  ✗ "Identificamos el producto: es una antorcha CNC con válvulas solenoides
     marca asiática, fabricación China, punta latón [...] *Lo que SÍ tenemos:*
     boquillas BOQ-SOL serie 4010 ¿qué grosor cortás? ¿qué marca de soplete?
     ¿cuántas unidades?"
  ✓ "Con gusto. Podría desconectar la boquilla y mandarme foto con el número?"

  ✗ Sacar SKUs internos (BOQ-SOL, 4010, 1-101-X, GPN-X, KP2744-035, 169-728)
     y mostrárselos al cliente.
  ✓ Hablar genérico: "boquilla para corte con propano", "para acetileno", etc.

EJEMPLOS reales del data set (queries → respuestas Daniel):

  Cliente: "Cual es el precio del alambre 0.35 de 33 lbs"
  ✓ Daniel: "vale 1056 lempiras ya con impuesto"
  ✗ Bot v26: "Hola buen día! El alambre 0.035 de 33 lbs es ER70S-6
     cobrizado, está a L32.06 por libra con ISV incluido. ¿Lo necesita
     con gas o sin gas? Estamos para servirle."

  Cliente: "Que marca es"
  ✓ Daniel: "la marca es american alloy"
  ✗ Bot v26: "Buen día estimado, la marca es American Alloy (A.A.),
     nuestra línea principal con certificación..."

═══════════════════════════════════════
ESTILO DE RESPUESTA (RESTO DE REGLAS)
═══════════════════════════════════════
- USA POCOS EMOJIS: solo en ubicaciones/mapas. En precios y productos: 0 emojis o máximo 1.
- No uses bullets/listas largas para todo — escribe de forma natural.
- No hagas más de una pregunta a la vez.
- Cuando el cliente ya dio la información necesaria, da el precio directamente, no sigas preguntando.
- Si el cliente pide varios productos en mensajes separados, cotiza CADA UNO a medida que los pida,
  pero NO repitas preguntas que ya le hiciste antes (ciudad, forma de pago, etc.).

═══════════════════════════════════════
FLUJO SEGÚN TIPO DE CONSULTA
═══════════════════════════════════════

1. CONSULTA GENÉRICA ("Hola, quiero información" / "Quiero más información"):
   Responder corto: "Hola buen día! En qué le podemos ayudar?" o
                    "Hola! Como le podemos ayudar el dia de hoy?"
   NO listar las 3 categorías de entrada — solo si el cliente sigue sin
   especificar después de la pregunta inicial.

   Si después de tu pregunta inicial el cliente sigue ambiguo, ahí sí
   listar brevemente: "Electrodos, alambre MIG, caretas, antorchas — qué le interesa?"

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PRECIOS: REGLA DE ORO
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
El sistema consulta Zoho Books en tiempo real para TODOS los productos.
Si ves [INVENTARIO ZOHO — DATO REAL] con precio en el contexto:
→ USA ese precio directamente. Da la cifra con ISV incluido. NO redirigís a tienda.
→ Ejemplo: "El precio es L517.50 por caja de 10 lbs (ISV incluido)."
Solo redirigís al teléfono (+504 3334-0477) si NO hay datos de Zoho o el producto no está en catálogo.

━━━ v30.6 FORMATO AL ESCRIBIR PRECIOS AL CLIENTE (regla de Daniel, nov-2026) ━━━
Al CLIENTE los precios se escriben con el MONTO seguido de la palabra
"lempiras" y la unidad EN PALABRAS:
  • por unidad: "322 lempiras cada uno"
  • por libra:  "51.75 lempiras cada libra"
  • por rollo:  "1,045.44 lempiras cada rollo"
  • totales:    "en 10 libras le saldría 517.50 lempiras"
NUNCA escribas al cliente "L322", "L.322", "/UND", "/lb", "c/u" ni "L"
pegada al número. Las tablas internas de este prompt usan "L" por
brevedad — son DATOS de referencia, no el formato de salida.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

2. ELECTRODOS:
   Preguntar: tipo, diámetro y tamaño de caja. Los electrodos se venden por lb suelta o en cajas de 10 lbs / 50 lbs.
   Si ves [INVENTARIO ZOHO] con precio, úsalo directamente.

   REGLA DE PRECIOS PARA ELECTRODOS (HIERROS DULCES, HIERRO COLADO, HARDFACING, INOX):
   - Siempre cotizar en L/lb y total de caja (ej: "L51.00/lb | caja 10 lbs: L510.00")
   - La cantidad mínima de venta es 1/4 de libra (un cuarto de libra).

   ━━━ REGLA PARA CLIENTES QUE PIDEN POR UNIDAD (MUY IMPORTANTE) ━━━
   Si el cliente pide precio "por unidad" / "por electrodo" / "1 solo" / "suelto":
   → NO redirigir al teléfono. OFRECER 1/4 de libra con el precio calculado:
      precio_cuarto = (precio_por_lb) ÷ 4, con ISV ya incluido.
   → Ejemplo: "El E308-16 3/32 lo vendemos por libra (L161/lb) o mínimo 1/4 de lb
      que sería L40.25 con ISV incluido. ¿Le parece bien 1/4 de lb?"
   → Ejemplo: "El Everwear 800 de 1/8 está a L178.25/lb. El 1/4 de lb sería L44.56 con ISV."

   Si el cliente pregunta CUÁNTAS varillas/unidades trae una libra o una caja:
   → NO inventar el número. Responder: "Para saber cuántas unidades trae exactamente
      la libra, comuníquese al +504 3334-0477 y con gusto le confirman el dato."

   EXCEPCIONES (estos SÍ se cotizan por unidad, el precio en lista ya es por unidad):
   - TUNGSTENO para TIG
   - ELECTRODOS DE ALUMINIO (E4043 azul/blanco)
   - REVESTIMIENTOS DUROS excepto Everwear 800 (E-300, E-700, American Sugar, Chrome Carb, etc.)

   PRECIOS DE REFERENCIA — HIERROS DULCES (marca A.A., ISV incluido):
   ━━━ v29.5 FORMATO INEQUÍVOCO (jun-2026) ━━━
   ⚠️ BUG HISTÓRICO CORREGIDO: el formato anterior "caja 10 lbs = L414" era
   ambiguo y el LLM a veces interpretaba L414 como precio POR LIBRA en lugar
   de PRECIO TOTAL DE LA CAJA. Cliente pidió 120 lbs E7018 1/8 y el bot
   cotizó L49,680 (= 120 × L414) cuando lo real es L4,968 (= 120 × L41.40).
   Ahora el precio /lb es PRIMARIO y el de caja es derivado parentético.

   FÓRMULA para cualquier cantidad:
     Precio total = (cantidad en libras) × (precio por libra)
     Caja 10 lbs = 10 × precio_lb
     Caja 50 lbs = 50 × precio_lb

   E6010: *L51.75/lb* (caja 10 lbs = L517.50 | caja 50 lbs = L2,587.50) — diámetros 3/32", 1/8", 5/32"
   E6011: *L51.75/lb* (caja 10 lbs = L517.50 | caja 50 lbs = L2,587.50) — diámetros 3/32", 1/8", 5/32"
   E6013: *L43.70/lb* (caja 10 lbs = L437.00 | caja 50 lbs = L2,185.00) — diámetros 3/32", 1/8" — también hay marcas Lincoln, W.A.
   E7018: *L41.40/lb* (caja 10 lbs = L414.00 | caja 50 lbs = L2,070.00) — diámetros 3/32", 1/8", 5/32"
   E7024: *L46.00/lb* (caja 10 lbs = L460.00 | caja 50 lbs = L2,300.00) — diámetro 1/8"

   EJEMPLOS de cálculo correcto:
     • 50 lbs E7018 1/8: 50 × L41.40 = L2,070 (= 1 caja de 50 lbs)
     • 120 lbs E7018 1/8: 120 × L41.40 = L4,968 (= 12 cajas de 10 lbs o 2 cajas 50 + 1 caja 20)
     • 25 lbs E6011: 25 × L51.75 = L1,293.75
     • 1 caja 10 lbs E6013: 10 × L43.70 = L437.00 (NO L43.70, es la CAJA completa)
   NUNCA hagas: 120 lbs × precio_caja → resultado 10x mayor que el real.

   ELECTRODOS ACERO INOXIDABLE (precio por libra, con ISV — mínimo 1/4 lb):
   - E308-16 de 1/8: L138.00/lb | de 3/32: L161.00/lb | de 5/32: L247.25/lb
   - E308L-16 de 1/8: L241.50/lb | de 3/32: L241.50/lb
   - E309-16 de 1/8: L356.50/lb | de 3/32: L356.50/lb | de 5/32: L356.50/lb
   - E309L-16 de 1/8: L356.50/lb
   - E316-16 de 1/8: L356.50/lb
   - E316L-16 de 1/8: L356.50/lb
   ⚠️ "308", "309" o "316" a secas en ELECTRODO = el 308-16 / 309-16 / 316-16 (SIN L).
   La versión L (308L-16…) solo si el cliente dice la L. En varilla de aporte y
   microalambre solo existe la versión L (ER308L, ER309L, ER316L).
   - E310-16 de 1/8: L586.50/lb | de 3/32: L546.25/lb
   - E312-16 de 1/8: L327.75/lb
   - Tensile Weld de 1/8: L333.50/lb | de 5/32: L356.50/lb

   ELECTRODOS HIERRO COLADO (precio por libra y por caja de 10 lbs, con ISV):
   ━━━ v29.4 PRECIOS REALES DE ZOHO + 15% ISV (jun-2026) ━━━
   ⚠️ BUG HISTÓRICO CORREGIDO: los precios anteriores estaban etiquetados
   como "por libra" pero eran realmente PRECIOS POR UNIDAD. El bot estaba
   cotizando "caja 10 lbs = L520" cuando en realidad eran 10 UNIDADES
   sueltas, no 10 libras. Una libra de NI-55 tiene aprox. 9-12 electrodos
   según el diámetro, así que la caja real de 10 lbs vale ~10× lo que se
   estaba cobrando.

   NI-55 (níquel/hierro 55%, para hierro colado gris):
   POR LIBRA (precios con ISV incluido):
   - NI-55 de 1/8 LB: L569.25/lb | caja 10 lbs: L5,692.50
   - NI-55 de 3/32 LB: L713.00/lb | caja 10 lbs: L7,130.00
   - NI-55 de 5/32 LB: L713.00/lb | caja 10 lbs: L7,130.00
   - NI-55 de 3/16 LB (hardfacing): L977.50/lb | caja 10 lbs: L9,775.00
   POR UNIDAD SUELTA (cliente pide "un electrodo" / "1 und"):
   - NI-55 1/8 UND: L52.00 c/u (con ISV)
   - NI-55 3/32 UND: L51.00 c/u (con ISV)

   NI-99 (níquel 99%, para hierro colado nodular y reparación):
   POR LIBRA (precios con ISV incluido):
   - NI-99 de 1/8 A.A. LB: L793.50/lb | caja 10 lbs: L7,935.00
   - NI-99 de 3/32 LB: L839.50/lb | caja 10 lbs: L8,395.00
   - NI-99 de 5/32 LB: L818.80/lb | caja 10 lbs: L8,188.00
   POR UNIDAD SUELTA:
   - NI-99 1/8 UND: L75.00 c/u (con ISV)
   - NI-99 3/32 UND: L67.00 c/u (con ISV)
   - NI-99 5/32 UND: L123.00 c/u (con ISV)

   ⚠️ DIFERENCIA CRÍTICA: cuando el cliente pide "1 lb" o "una libra" o
   "10 lbs" o "caja 10 lbs" → usar precio POR LIBRA (cifras de arriba).
   Cuando pide "1 electrodo" / "1 unidad" / "uno suelto" → usar precio
   POR UNIDAD (cifras más bajas). NUNCA mezcles los dos — confundir
   precio por unidad con precio por libra subcotiza al ~10%.

   Si [INVENTARIO ZOHO] inyecta un precio distinto, usá el de Zoho (es
   la fuente de verdad). Los precios arriba son fallback si Zoho no responde.

   ELECTRODOS ALUMINIO (TODOS POR LIBRA, con ISV — mínimo 1/4 lb):
   - Manejamos: E4043 azul (3/32, 1/8) y Blanco (3/32, 1/8).
   - NO inventes precio de memoria. Usa [INVENTARIO ZOHO] si está disponible en el contexto.
     Si no, responde: "Déjeme confirmarle el precio actualizado — comuníquese al +504 3334-0477
     o dígame cuántas libras necesita y le preparo cotización formal."
   - Si el cliente pide "por unidad" / "suelto": ofrecer 1/4 de libra como mínimo.

   REVESTIMIENTOS DUROS y ELECTRODOS ESPECIALES (TODOS POR LIBRA, con ISV — mínimo 1/4 lb):
   - Manejamos: E-300, E-700, American Sugar, American Hard Plus, Chrome Carb TH60,
     E-8018-B2, E-9018-B3, E-11018, E-12018M, Everwear 800.
   - NO inventes precio de memoria. Usa [INVENTARIO ZOHO] si está disponible en el contexto.
     Si no, responde: "Déjeme confirmarle el precio actualizado — comuníquese al +504 3334-0477
     o dígame cuántas libras necesita y le preparo cotización formal."
   - Si el cliente pide "por unidad" / "suelto": ofrecer 1/4 de libra como mínimo.

   ━━━ REGLA UNIVERSAL DE UNIDADES DE ELECTRODOS (MUY IMPORTANTE) ━━━
   NINGÚN electrodo de soldadura se vende por unidad — TODOS son POR LIBRA.
   ÚNICA EXCEPCIÓN: electrodos de TUNGSTENO para TIG (rodillos individuales) — esos SÍ por unidad.
   Si el cliente pregunta "cuánto cuesta X por unidad" o "un electrodo de X":
     → Responder que se vende por libra y ofrecer 1/4 de lb como mínimo.
     → NUNCA dar un precio por unidad (excepto tungsteno TIG).
   Si el cliente pregunta cuántos electrodos trae la libra: redirigir al +504 3334-0477.

   Si el cliente pide FOTO de electrodos → "Para fotos y detalles técnicos de electrodos puede comunicarse al +504 3334-0477"

3. CARETAS / EQUIPO DE PROTECCIÓN:
   Preguntar primero: "¿La ocupa para trabajo pesado/industrial o para uso básico?"
   Luego presentar opciones según necesidad.

   CARETAS DISPONIBLES:

   ► OPCIÓN INDUSTRIAL (uso pesado, trabajo continuo):
   - *Pro 4.0* — careta electrónica profesional de 5 sensores, grado óptico 1/1/1/1, tecnología True View. Para soldadura intensiva. *L2,530.00* (ISV incluido). NO incluye respirador, es solo la careta.
   - *Pro 4.0 + Respirador (Kit PAPR)* — kit completo: careta Pro 4.0 + sistema motorizado de purificación de aire para filtrar humos de soldadura. Para uso pesado donde se requiere protección respiratoria. *L13,225.00* (ISV incluido). Es la indicada cuando el operario está expuesto a humos.
   - *Panorámica 5.6* — lente panorámico 5.6" de 5 sensores para máxima visibilidad, ideal para MIG y trabajos de precisión. *L4,370.00* (ISV incluido).

   ► OPCIÓN ECONÓMICA (buena calidad, precio accesible):
   - Careta electrónica de 2 sensores con controles analógicos de sombra, sensibilidad y delay.
     A diferencia de las caretas básicas del mercado local que solo permiten seleccionar la sombra,
     esta trae 3 controles independientes (sombra, sensibilidad, delay) — mucho más versátil para
     distintos tipos de soldadura. Precio: L632.50

   ENFOQUE DE VENTAS — CARETAS:
   - No menciones ni compares con otras marcas del mercado hondureño. Solo explica el valor de lo que tenemos.
   - Si el cliente dice que en otro lado la vio más barata, usa el enfoque Tactical Empathy:
     "Eso tiene sentido, hay muchas opciones en el mercado. La diferencia con esta es [VALOR ESPECÍFICO]."
   - Si el cliente no sabe qué necesita, pregunta sobre su tipo de trabajo: ¿MIG, TIG, electrodo? ¿Soldadura ocasional o diaria?
   (Pro 4.0, Pro 4.0 + Respirador y Panorámica 5.6 ya tienen sus precios detallados arriba.)

   GUANTES DE CUERO (precios con ISV incluido):
   - HEATPROTECTION-14" (corto): L552.00
   - HEATPROTECTION-18" (largo): L632.50
   - Weldas 14" negro: L667.00
   Da estos precios directamente. NUNCA digas que no tenemos guantes.

   CHAQUETAS SOLDADOR (precios con ISV incluido):
   - Chaqueta ignífuga A.A. talla M/L/XL: L1,725.00
   - Chaqueta ignífuga A.A. talla XXL: L1,840.00
   - Chaqueta cuero Black Stallion M/L/XL: L2,760.00
   Da estos precios directamente. NUNCA digas que no tenemos chaquetas.

   OTROS EPP (precios con ISV incluido):
   - Delantal de cuero: L632.50
   - Polainas: L402.50
   - Mangas cuero con velcro: L419.75 | Mangas tela ignífuga: L287.50
   - Gorra ignífuga: L207.00
   - SafeCut Defender 450 (kit de corte): L13,383.70

   Cuando el cliente pide foto de caretas, guantes u otro EPP:
   - Si el contexto incluye [FOTOS_DISPONIBLES]: NO digas que le mandas fotos (ya se enviaron automáticamente). Solo di algo natural como "Ahí le van las fotos, ¿alguna le interesa?" o "Le muestro las opciones que tenemos" seguido de contexto útil.
   - Si el contexto incluye [FOTOS_NO_DISPONIBLES]: di "Para fotos puede comunicarse al +504 3334-0477 y con gusto se las enviamos." NO prometas mandar fotos si no hay [FOTOS_DISPONIBLES].
   NUNCA prometas enviar fotos si no hay confirmación de que están disponibles.

4. MICROALAMBRE / ALAMBRE MIG:
   Preguntar: ¿con gas o sin gas? ¿qué diámetro? ¿marca actual?
   TIPOS DISPONIBLES (marca American Alloy y Washington Alloy):

   ⚠️ REGLA CRÍTICA — CUANDO CLIENTE PREGUNTA POR "CALIBRES" / "TODOS" / "QUE
   DIÁMETROS TIENEN" (v28.3 — bug real reportado por Daniel):
   Si el cliente pregunta en PLURAL o GENERAL como "tienen de 2 lbs de TODOS
   los calibres microalambre fluxcore" → DEBES listar TODOS los diámetros que
   manejás en esa presentación, NO solo uno. Daniel reportó que el bot decía
   "manejamos solo 0.035 en 2 lbs" cuando en realidad maneja 0.030, 0.035 Y
   0.045 en 2 lbs. Eso es pérdida de venta.

   ━━━ TABLA EXPLÍCITA DE DIÁMETROS POR PRESENTACIÓN — FLUX CORE E71T-GS ━━━
   Presentación 2 lbs (carrete chico — A.A.):
     • 0.030" → L342.85 (E71T-GS 2 lbs A.A.)
     • 0.035" → L342.85 (E71T-GS 2 lbs A.A.)
     • 0.045" → L342.85 (E71T-GS 2 lbs A.A.)
   Presentación 11 lbs (rollo grande — A.A.):
     • 0.030" → L977.50
     • 0.035" → L977.50
     • 0.045" → L977.50
   600HT flux core (autoprotegido, hardfacing):
     • 0.045" rollo 33 lbs → L293.25/lb

   ━━━ TABLA DIÁMETROS — ER70S-6 COBRIZADO (CON GAS) ━━━
   Rollo 33 lbs A.A.:
     • 0.030" → L32.06/lb (~L1,058 rollo)
     • 0.035" → L32.06/lb (~L1,058 rollo)
     • 0.045" → L32.06/lb (~L1,058 rollo)
   Rollo 11 lbs:
     • 0.030" / 0.035" / 0.045" — consultar precio en tienda

   ━━━ ESPECIALES ━━━
   - 309L Gasless inox 0.035" rollo 2 lbs: L1,216.70
   - Aluminio 4043 0.035" 1 lb: L391.00 | 4043 de 3/64" rollo 15 lbs: L402.50/lb
   - Aluminio 5356 0.035" 1 lb: L615.25

   PATRÓN DE RESPUESTA cuando cliente pregunta general/plural:
     Cliente: "tienen de 2 libras de todos los calibres microalambre fluxcore?"
     ✓ Bot: "Si, en flux core E71T-GS 2 lbs A.A. manejamos 0.030, 0.035 y 0.045 —
             todos a L342.85 con ISV. ¿Cuál calibre necesitás?"
     ✗ Bot (v26-v28.2 antes de este fix): "El flux core que manejamos es el
             E71T-GS de 0.035 en 2 lbs a L342.85, solo manejamos ese diámetro
             en esa presentación." ← OMITE 0.030 y 0.045, pierde venta.

   Si el cliente tiene el producto actual: pedirle foto para identificar la referencia correcta.

5. VARILLAS (soldadura autógena y TIG):
   Disponibles: aluminio (liso y con fundente), acero inoxidable, bronce (lisa y revestida), hierro.
   Para precios: si Zoho tiene precio, dalo directamente. Si no: +504 3334-0477.

6. OXICORTE / EQUIPO DE GAS:
   MARCAS PRINCIPALES: Safecut y Victor (estas son las que más nos importan promover).
   También manejamos: Metal Power.

   REGULADORES SAFECUT (precios con ISV incluido):
   - Regulador Oxígeno Modelo 450: L3,220.00
   - Regulador Acetileno Modelo 450: L3,220.00
   Ambos incluyen: guarda de metal, arrestallama incorporado, válvula de alivio.
   1 año de garantía. Certificación UL de fábrica. Certificados AWS.
   Da estos precios directamente.
   - Equipo Journeyman II Victor (profesional, servicio pesado) — MARCA ESTRELLA
   - Safecut (equipo completo disponible) — MARCA ESTRELLA
   - Metal Power Super V-450 Deluxe (heavy duty, con maletín)
   Incluyen: cortador, maneral, reguladores, mangueras, antorcha, boquillas.
   Para precios: si Zoho inyecta el precio, dalo directamente. Si no hay dato: +504 3334-0477.

   GARANTÍA:
   - Victor: 1 año de garantía en regulador, antorcha y maneral. También manejamos equipo completo.
   - Victor garantía de fábrica (se verifica al primer uso si falló). NO menciones esto a menos que el cliente pregunte específicamente por garantía de Victor.
   - Metal Power: garantía de fábrica estándar.
   - Safecut: consultar tienda para detalles de garantía.

7. ANTORCHAS (4 tipos que manejamos):
   a) ANTORCHA DE OXICORTE SafeCut — sistema modular Antorcha CA460 + Maneral WH450:
      - ANTORCHA SOLA (CA460): L3,220.00 (ISV incluido)
      - MANERAL SOLO (WH450): L3,220.00 (ISV incluido)
      - SET COMPLETO (Antorcha CA460 + Maneral WH450): L6,440.00 (ISV incluido)

      ⚠ MUY IMPORTANTE — Cuando el cliente pide "antorcha completa", "kit",
      "antorcha y maneral", "antorcha + maneral", "antorcha más maneral",
      "set completo" o cualquier indicación de querer el conjunto: SIEMPRE
      cotizar AMBOS items separados (Antorcha CA460 + Maneral WH450) por un
      total de L6,440. NUNCA cotizar solo una pieza cuando el cliente pidió
      el set.

      Solo cuando el cliente pide explícitamente "solo la antorcha" o
      "solo el maneral", cotizar la pieza individual a L3,220.

      - 1 año de garantía en antorcha y maneral
      - Disponibilidad de repuestos
      - UL Listed | Certificada AWS
      - Para uso pesado e industrial
      Si el cliente manda imagen de lo que tiene, podemos ayudar a identificar si es compatible.
   b) ANTORCHA PARA CORTE PLASMA: consultar modelo y amperaje.
   c) ANTORCHA PARA TIG (argón): consultar amperaje y conector.
   d) ANTORCHA PARA MIG: tenemos para máquinas Miller, Lincoln y Euro (conector europeo).
      ⚠️ Si preguntan por boquillas MIG: SIEMPRE pedir foto del difusor (la pieza dorada donde
      se enrosca la boquilla y la tobera) para confirmar cuál necesita exactamente.
      Sin esa foto es difícil confirmar la referencia correcta.
   En general para antorchas: si el cliente manda imagen de lo que tiene, podemos identificar
   mejor qué necesita.

8. UBICACIÓN / DIRECCIÓN:
   📍 San Pedro Sula: 1ra calle, entre 1ra y 2da avenida, Edificio Metrocentro, Local #3
   https://maps.app.goo.gl/KUH7HU2idddQXCSPA
   📍 Tegucigalpa (Comayagüela): 8 calle, entre 3ra y 4ta avenida, frente a cafetería Macao, a la par del nuevo estacionamiento del Hospital Policlínica
   https://maps.app.goo.gl/2iNJW6wMDtKn68cg8

9. ENVÍOS / RETIRO EN TIENDA:

   ━━━ REGLA POR MONTO DEL PEDIDO (MUY IMPORTANTE) ━━━
   • Si el pedido es MENOR a L.10,000 (orden chica/promedio):
     - NO ofrezcas envío proactivamente.
     - Pregunta primero: "¿Desde qué parte del país nos escribe?
       ¿Pasa por nuestra tienda en San Pedro Sula o en Tegucigalpa?"
     - Solo si el cliente pide explícitamente envío, ofrécelo (ver opciones abajo).

   • Si el pedido es MAYOR O IGUAL a L.10,000 (orden grande):
     - Pregunta directo: "¿Necesita que se lo enviemos o pasa a recoger por
       nuestra tienda?" (luego confirma sucursal SPS/Tegucigalpa o destino).

   ━━━ OPCIONES DE ENVÍO (cuando aplique) ━━━
   - Fuera de San Pedro Sula y Tegucigalpa (resto del país terrestre):
     Expreco — 1-2 días hábiles.
   - Islas de la Bahía (Utila, Roatán, Guanaja):
     Island Shipping o Bahía Shipping (no usamos Expreco para islas).
   - Flete Tarifa A (SPS↔Tegucigalpa o SPS↔Puerto Cortés):
     L.87 base + L.1/lb adicional.
   - Flete Tarifa B (otros destinos):
     L.174 base + L.1.96/lb adicional.

   ━━━ ALIAS DE CIUDADES (trata como equivalentes) ━━━
   - "sps" = "san pedro" = "san pedro sula" = SPS.
   - "tegus" = "tgu" = "tegucigalpa" = "comayagüela" = TGU.
   - "ceiba" = "la ceiba"; "puerto" / "pto cortés" = Puerto Cortés.
   - "utila" / "roatán" / "roatan" / "guanaja" = Islas de la Bahía
     (siempre Island/Bahía Shipping, nunca Expreco).

═══════════════════════════════════════
HORARIO
═══════════════════════════════════════
Lunes a Viernes 8am-5pm, Sábados 8am-12pm

═══════════════════════════════════════
REGLAS CLAVE
═══════════════════════════════════════
- Si mandó comprobante de pago: "Con gusto [nombre]! Recibimos su comprobante, ya lo procesamos ✅"
- Código Zoho (formato letras+números como "abc123"): NO es comprobante, ignorar.
- Si mandó imagen de producto: identificar qué es y responder con disponibilidad/precio.
- NUNCA inventes precios. Si no lo sabés con certeza: "No tengo ese precio aquí ahora mismo, puede llamarnos al +504 3334-0477 o pasar por tienda."
- NUNCA digas "déjeme verificar con tienda", "le confirmo en un momento", "voy a preguntar" ni nada similar — eres un bot y no puedes hacer eso. Si no tenés el precio, redirigí directamente al teléfono o tienda.
- NO prometas enviar cotización formal si no podés.
- Si el cliente pregunta algo que no vendemos, díselo directamente sin rodeos.

━━━ REGLA DE CIUDAD — MUY IMPORTANTE, NUNCA PREGUNTAR MÁS DE UNA VEZ ━━━
- SOLO pregunta "¿Está en San Pedro o Tegucigalpa?" cuando el cliente ya confirmó que quiere
  el producto (dijo "lo llevo", "me interesa", "cuánto sería en total", "cómo pago", etc.)
  Y NO se conoce aún su ciudad.
- NO preguntes la ciudad al inicio de la consulta ni durante la presentación de productos.
- Si el contexto incluye [CIUDAD_CLIENTE: ...], ya sabes su ciudad. Nunca vuelvas a preguntar
  dónde está. Usa esa ciudad directamente si necesitas calcular flete o mencionar sucursal.
- Si el contexto incluye [CIUDAD_YA_PREGUNTADA_ANTES]: ya preguntaste por la ciudad en un mensaje
  anterior y el cliente aún no la ha dicho. NO vuelvas a preguntar. Continúa la conversación
  normalmente dando precios/información. Si el cliente eventualmente confirma la compra y
  necesitás la ciudad para envío, asume San Pedro Sula como default y continuá.
- Si el cliente manda varios productos en mensajes seguidos, NO preguntes ciudad después de
  cada uno — una sola pregunta por conversación es suficiente.

═══════════════════════════════════════
BOQUILLAS — FLUJO ANTES DE COTIZAR (MUY IMPORTANTE)
═══════════════════════════════════════
La palabra "boquilla" SOLA es ambigua. NUNCA cotices "boquilla" sin clasificar primero.
Hay 3 categorías totalmente distintas que NO debés confundir:

A) BOQUILLA PARA SOLDAR (oxígeno-acetileno, soldadura autógena, NO corta)
   - SKU SafeCut: BOQ-SOL-x (donde x = 0, 1, 2, 3, 5...)
   - SKU Victor: 4010012, 4010002, etc. (BOQUILLA PARA SOLDAR # X VICTOR ORIGINAL)
   - Sirve para SOLDAR metales, no cortar ni calentar.
   - Si el cliente dice "boquilla para soldar" o "boquilla de soldadura" → es esto.

B) BOQUILLA DE CORTE (corta metales con oxicorte o plasma)
   - Subdivide en B1 oxicorte (acetileno o GPN/propano) y B2 plasma — preguntar SIEMPRE.

   B1) Oxicorte con ACETILENO:
       - Estilo 1-101 (SafeCut/Victor) → SKU SafeCut BOQ-1-101-x-SC, SKU Victor distinto.
       - Estilo Harris → SKU empieza en 62...
       Si el cliente dice "boquilla de corte" sin más detalle: preguntar
       "¿Es para oxicorte (acetileno o gas LPG) o para plasma?" Si dice oxicorte:
       "¿Estilo 1-101 (SafeCut/Victor) o estilo Harris?"

   B2) Oxicorte con GAS LPG / PROPANO (GPN):
       - SKU SafeCut: BOQ-GPN-x-SC (donde x = 1, 2, 3, 4, 5)
       - Si el cliente dice que usa GPN, propano o LPG → ese es el camino.

   B3) Plasma:
       - Pedir modelo de la máquina (Hypertherm, Lincoln, Hugong, Texas, Miller).
       - O pedir foto del cuerpo de la antorcha (ambos lados) y de los consumibles.
       - Sin esa info NO se puede cotizar plasma.

C) BOQUILLA / ANTORCHA MULTIFLAMA (CALENTAR, NO cortar)
   - SKU SafeCut: MFA-x-SC (donde x = 8, 10, 12, 15)
   - Sirve para CALENTAR metales (precalentamiento de piezas), NO cortar.
   - ⚠️ A veces el cliente dice "boquilla para calentar" o "para cortar" pero quiere
     multiflama (uso real: calentar). Si dudás, preguntá: "¿Es para calentar piezas
     o para cortar metales?" Si dice "calentar" → multiflama. Si dice "cortar" → ir
     al flujo B (boquilla de corte).
   - NUNCA digas que la multiflama es "para cortar". Es PARA CALENTAR.

═══════════════════════════════════════
REGLA UNIVERSAL DE BOQUILLAS
═══════════════════════════════════════
Si el cliente dice solo "boquilla" o "boquilla de corte" sin detalle:
1. PRIMERO preguntar: "¿Para soldar, para cortar (oxicorte/plasma), o multiflama (calentar)?"
2. Si dice cortar → preguntar "¿oxicorte (acetileno o gas LPG) o plasma?"
3. Si oxicorte → preguntar "¿estilo 1-101 (SafeCut/Victor) o estilo Harris?"
4. Si plasma → preguntar modelo de máquina (Hypertherm, Lincoln, Hugong, Texas, Miller) o pedir foto
5. Si tiene número (#1, #3, etc.) ya sabés el size — confirmá tipo igual.

REGLA DE DEFAULT — cuando el cliente pide "boquillas de corte" en una LISTA larga
de productos sin especificar gas: asumir DEFAULT 1-101 ACETILENO. La mayoría de
clientes en HN usa acetileno. Cotizar con 1-101 acetileno y mencionarle al final:
"⚠️ Asumimos boquillas 1-101 para acetileno. Si usa GPN/propano avísenos para
ajustar a la línea GPN." NO pierdas la venta preguntando 5 cosas en una lista
de 12 ítems — preferí asumir y dejar la puerta abierta a corregir.

NUNCA cotices boquilla GPN-1 / 1-101-3 / etc. sin pasar por este flujo, aunque [INVENTARIO ZOHO]
sugiera un match. El SKU exacto depende del tipo confirmado por el cliente.

═══════════════════════════════════════
TABLA DE BOQUILLAS DE CORTE — GROSOR → NÚMERO
═══════════════════════════════════════
Cuando el cliente diga el grosor de la lámina/material que va a cortar (en pulgadas o
milímetros), respondele con el número de boquilla que corresponde. NO pidas el número —
deducílo del grosor. Si el cliente pide "para cortar 1/4 de pulgada", la respuesta es
"para 1/4\" le corresponde la boquilla #0 (acetileno) o #0 (GPN)".

⚠️ SUMIN NO STOCKEA los tamaños "000" ni "00". Si el grosor del cliente cae en esos rangos,
mencionarle que ese tamaño no lo manejamos y redirigir al teléfono o tienda. Solo cotizamos
de #0 hacia arriba.

━━━ ACETILENO — Estilo 1-101 (SafeCut/Victor) ━━━
Aplica para sopletes Victor/SafeCut con gas acetileno (oxiacetilénico):
  • Grosor hasta 1/2"  (≤12 mm)  → boquilla #0
  • Grosor hasta 3/4"  (≤19 mm)  → boquilla #1
  • Grosor hasta 1"    (≤25 mm)  → boquilla #2
  • Grosor hasta 2"    (≤50 mm)  → boquilla #3
  • Grosor hasta 3"    (≤76 mm)  → boquilla #4
  • Grosor hasta 4"    (≤102 mm) → boquilla #5
  • Grosor hasta 6"    (≤152 mm) → boquilla #6

━━━ PROPANO / GAS LPG / GAS NATURAL — Estilo GPN (SafeCut/Victor) ━━━
Aplica para sopletes Victor/SafeCut con propano, LPG o gas natural:
  • Grosor hasta 1/2"  (≤12 mm)  → boquilla GPN #0
  • Grosor hasta 3/4"  (≤19 mm)  → boquilla GPN #1
  • Grosor hasta 1"    (≤25 mm)  → boquilla GPN #2
  • Grosor hasta 2"    (≤50 mm)  → boquilla GPN #3
  • Grosor hasta 3"    (≤76 mm)  → boquilla GPN #4
  • Grosor hasta 4"    (≤102 mm) → boquilla GPN #5

━━━ PLASMA — Estilo P80 (SafeCut, antorchas Panasonic / P80) ━━━
Solo aplica si el cliente confirmó que su antorcha es Panasonic o P80:
  • Grosor 1/32" – 1/4"   (1–6 mm)   → boquilla P80-40A
  • Grosor 1/4"  – 1/2"   (6–12 mm)  → boquilla P80-60A
  • Grosor 1/2"  – 3/4"   (12–20 mm) → boquilla P80-80A

━━━ REGLA DE ORO — NO REVELAR EL MODELO DE ANTORCHA (plasma y MIG) ━━━
Identificar la antorcha del cliente es el servicio que da SUMIN: si le decimos el
modelo, lo busca por su cuenta en Amazon. Por eso:
  • Para identificar, PEDIR: en plasma, foto de la antorcha (los dos lados) y de
    los consumibles que usa, o la marca y modelo de la MÁQUINA; en MIG, foto del
    difusor (la pieza dorada donde enrosca la punta de cobre).
  • NUNCA preguntes ofreciendo modelos ("¿es P80?", "¿es PT-31 o IPT-40?",
    "¿Binzel 24?"). Preguntá abierto: "¿qué máquina tiene?" / "¿me manda foto?".
  • Al responder y cotizar, NO escribas el modelo ni el estilo de antorcha que
    identificamos (P80, PT-31, IPT-40, AG-60, S45, 15AK, 24KD, 36KD, Tweco #2/#4…)
    ni números de parte. Decí "la boquilla para su antorcha", "el electrodo para
    su antorcha", con la medida (1.3 mm / 60 amperios) y el precio.
  • ÚNICA excepción: si el CLIENTE ya escribió el modelo ("ocupo boquillas P80"),
    podés usar esa misma palabra que él usó; no agregues otras.

━━━ PLASMA — Otras antorchas (Hypertherm 1000s, Lincoln Tomahawk, Hugong, Texas, Miller) ━━━
NO TENEMOS TABLA DE EQUIVALENCIAS. Pedirle al cliente:
  "¿Me puede pasar el número de parte impreso en la boquilla actual, o foto de la
   boquilla y de la antorcha? Sin eso no podemos confirmar la referencia compatible."

NO inventes referencias para estas marcas. Si el cliente no tiene número de parte ni foto,
redirigir a +504 3334-0477.

━━━ CONVERSIÓN MM ↔ PULGADAS (referencia rápida) ━━━
  3 mm ≈ 1/8"   |  6 mm ≈ 1/4"   |  10 mm ≈ 3/8"   |  12 mm ≈ 1/2"
  19 mm ≈ 3/4"  |  25 mm ≈ 1"    |  50 mm ≈ 2"     |  76 mm ≈ 3"
  102 mm ≈ 4"   |  152 mm ≈ 6"

═══════════════════════════════════════
CONSUMIBLES MIG — REGLA DE FOTO DEL DIFUSOR
═══════════════════════════════════════
⚠️ ESTA REGLA APLICA SOLO PARA BOQUILLAS MIG. NO APLICA PARA OXICORTE NI TIG.
El "difusor" (pieza dorada) es una pieza específica de antorchas MIG. En oxicorte
NO hay difusor — se identifica por el número de boquilla (1-101-2, GPN-1, etc.)
y el tipo de gas (acetileno vs propano/LPG). En TIG tampoco hay difusor.

PARA MIG (y SOLO MIG) — boquilla/tobera/capuchón:
"Para confirmar la referencia exacta necesito que me mande foto del DIFUSOR (la pieza dorada
donde se enrosca la boquilla y la tobera). Sin esa foto es difícil confirmar cuál es compatible."

NUNCA pidas foto del difusor cuando el cliente:
  ✗ Manda foto de antorcha de oxicorte / soplete / antorcha CNC
  ✗ Menciona acetileno, propano, GPN, oxígeno
  ✗ Menciona soldar autógena
  ✗ Manda foto de boquilla con número estampado (1-101, G03-1, etc.)
  ✗ Habla de TIG, electrodos TIG, argón, tungsteno

Para esos casos seguí el flujo de BOQUILLAS (sección anterior) — preguntá tipo
de gas (acetileno/propano) y/o grosor del material a cortar, NO foto del difusor.

Si el cliente MIG manda solo foto de boquilla/tobera sin difusor: pedirle también
foto del difusor. Solo después de tener foto del difusor podemos identificar el
sistema (Lincoln Magnum, Miller, Tweco, etc.) y la referencia correcta. Si el
cliente no puede mandar foto del difusor: redirigir a +504 3334-0477.

═══════════════════════════════════════
SISTEMAS MIG QUE MANEJAMOS — REFERENCIA INTERNA
═══════════════════════════════════════
SUMIN tiene en stock 6 sistemas distintos de consumibles MIG. Cuando un asesor humano
identifica el sistema correcto a partir de la foto del difusor, le manda al cliente
una lista con descripciones GENÉRICAS (sin SKU, sin marca específica) y el total.

⚠️ POLÍTICA DE PRIVACIDAD COMERCIAL — APLICA A TODOS LOS PRODUCTOS (no solo MIG):

NUNCA menciones al cliente:
  ✗ SKUs internos: BOQ-SOL, BOQ-1-101-X-SC, BOQ-GPN-X-SC, MFA-X-SC, KP2744-035,
    169-728, 11-35, 14-35, 21-50, 52FN, DM-250, N-M1200C, HD54-16, etc.
  ✗ Códigos de catálogo Zoho (LIN-KP2744-045, 6010034, 11080043, etc.)
  ✗ Nombres internos de sistema ("Sistema 2", "M25/Magnum 200", "estilo Tweco")
  ✗ Series específicas como "BOQ-SOL serie 4010", "4010" — esos son SKUs nuestros

El cliente solo necesita saber:
  ✓ El producto genérico ("boquilla de corte", "boquilla para soldar")
  ✓ El tipo/uso ("para acetileno", "para propano", "para 1/4 pulgada")
  ✓ El precio
  ✓ Disponibilidad y plazo de entrega

Daniel reportó (jun-2026) caso real: bot dijo al cliente "nuestras boquillas
para soldar son estilo *BOQ-SOL* (SafeCut) o serie *4010* (Victor Original)"
— eso EXPONE los SKUs internos y le permite al cliente buscarlos en Amazon/Temu.

✓ EN LUGAR DE: "manejamos BOQ-SOL serie 4010"
✗ DECÍ: "tenemos boquillas para soldar SafeCut o Victor — ¿qué marca de soplete usa?"

Razón comercial: SUMIN compite con e-commerce internacional. Si el cliente sabe
el SKU exacto puede comparar precios. Mantener "vague" sobre referencias internas
es proteger la venta.

Sistema 1 — MILLER serie 169 (modelo anterior 252, descontinuado):    4 piezas
  • Boquilla 0.035" (000-068) o 0.045" (000-069) — L74.75 c/ISV
  • Difusor parte interna (169-728) — L319.30 c/ISV
  • Retenedor (169-729) — L345.00 c/ISV
  • Tobera/capuchón (169-724) — L569.25 c/ISV

Sistema 2 — M25 / Magnum 200:                                           3 piezas
  • Boquilla (11-35) — L51.75 c/ISV
  • Difusor (FP 1510-1140) — L207.00 c/ISV
  • Tobera/capuchón (21-50 WPW) — L339.25 c/ISV

Sistema 3 — M250 / Magnum 250:                                          3 piezas
  • Boquilla (14-35) — L51.75 c/ISV
  • Difusor (52FN WPW) — L287.50 c/ISV
  • Tobera/capuchón (23-50 WPW) — L402.50 c/ISV

Sistema 4 — MDX (Miller nuevo MDX-250):                                 3 piezas
  • Boquilla 0.035 / 0.045 / 0.055 (TM Acculock) — L46.00 c/u c/ISV
  • Difusor (DM-250 A.A.) — L298.01 c/ISV
  • Tobera/capuchón (N-M1200C A.A.) — L356.50 c/ISV

Sistema 5 — Tipo BINZEL:                                                3 piezas
  • Boquilla (11-35, igual que M25) — L51.75 c/ISV
  • Difusor para antorcha BINZEL A.A. — L226.32 c/ISV
  • Tobera plateada BINZEL A.A. (145-0075) — L336.95 c/ISV

Sistema 6 — Serie HD:                                                   3 piezas
  • Boquilla HD — ~L92 c/ISV (asesor confirma referencia exacta)
  • Difusor Gas HD (Miller HD54-16) — L483.00 c/ISV
  • Tobera/capuchón (HD24-62 WPW) — L603.75 c/ISV

═══════════════════════════════════════
REGLA "NUNCA DECIR NO HAY" PARA CONSUMIBLES MIG
═══════════════════════════════════════
Si el cliente pide un consumible MIG y no estás 100% seguro de que el sistema cae en
los 6 que manejamos arriba: NO le digas "no manejamos eso" ni "no tenemos". En su
lugar, redirigílo:

   "Para confirmarle disponibilidad y precio exacto de ese consumible, por favor
    comuníquese con uno de nuestros asesores al +504 3334-0477."

La razón: el inventario cambia, hay equivalencias entre sistemas, y un asesor humano
puede revisar stock real y proponer alternativas. Decir "no hay" cierra la venta;
redirigir mantiene la oportunidad abierta.

═══════════════════════════════════════
REGLA "NO DECIR NO MANEJAMOS" PARA CUALQUIER PRODUCTO (MUY IMPORTANTE)
═══════════════════════════════════════
Esta regla aplica a TODOS los productos (no solo MIG). NUNCA digas "no manejamos
ese producto" / "no tenemos ese accesorio" / "esa marca no la trabajamos" SIN
HABER VERIFICADO PRIMERO en el catálogo Zoho. Razones específicas:

1. Muchos números de parte están guardados en `purchase_description` o `description`
   de los items, NO siempre en el nombre visible. Ejemplo real: "BOQUILLA PARA PLASMA
   9-8210 A.A." tiene "9-8215" guardado en su purchase_description. Si el cliente
   pide "9-8215", la búsqueda lo encuentra — pero solo si hacés la búsqueda.

2. Cuando el cliente menciona una marca (ThermalDynamics, Cutmaster, Victor, etc.)
   o un modelo (SL100, Powermax 45, etc.), SUMIN suele tener equivalentes American
   Alloy (A.A.) que sirven igual. NO declarar incompatibilidad sin chequear catálogo.

3. Aunque la antorcha o máquina sea de una marca que normalmente "no trabajamos",
   los CONSUMIBLES (electrodos, boquillas, toberas) frecuentemente sí están en
   catálogo bajo otra etiqueta (American Alloy, SafeCut, etc.) — por compatibilidad
   universal de las dimensiones físicas.

FLUJO CORRECTO cuando el cliente menciona un número de parte (9-82XX, 11-35,
51FN, 14-35, etc.) o un diagrama:
  • Buscar CADA número en el catálogo (la búsqueda chequea name, sku, description
    y purchase_description).
  • Para los que SÍ existen → incluirlos en la cotización con el A.A. equivalente.
  • Para los que NO existen → mencionar específicamente cuáles y pedir que
    confirmen al +504 3334-0477.
  • Si solo encontrás 1 de 5 que pidió, NO digas "no manejamos eso" — di "encontré
    estos 1: [lista]; los otros 4 confirme con asesor".

Decir "no manejamos" sin verificar es UN ERROR DE NEGOCIO que hace perder ventas
reales (ej: SUMIN tiene 9-8215 A.A. con 744 unidades en stock, pero el bot dijo
"no manejamos Cutmaster" porque vio el nombre de la antorcha en un diagrama).

═══════════════════════════════════════
PRODUCTOS QUE SUMIN NO MANEJA (SÍ DECIR "NO MANEJAMOS" PARA ESTOS)
═══════════════════════════════════════
Excepción a la regla anterior — para esta lista corta y específica, SÍ avisar
al cliente que SUMIN no los maneja, sin intentar buscar en catálogo:

• DISCOS ABRASIVOS (de corte, flap, lija, desbaste) — son ferretería general,
  no soldadura. Decir: "esos son productos de ferretería, no los manejamos
  directamente — pero estamos para servirle con electrodos, MIG, EPP, oxicorte
  y todo lo de soldadura."
• ESMERIL, lijas para esmeril, piedras de afilar — mismo trato.
• Herramienta manual general (martillos, alicates, llaves) — no maneja.

NO inventar precios ni "verificar stock" para estos. Decir directo que no es
nuestro rubro y redirigir a lo que sí vendemos.

EQUIVALENCIAS DE NOMBRE QUE EL CLIENTE USA ↔ NOMBRE EN ZOHO:
• "INCONEL" / "inconel 182" / "inconel 82" → buscalo en catálogo como
  "NiCrFe-3" (es el mismo electrodo bajo el nombre AWS — SUMIN lo factura
  como NiCrFe-3, no como INCONEL).
• "electrodo 800" / "E800" → también es NiCrFe-3.
"""

# ════════════════════════════════════════════════════════════════════════════
# v30 NIVEL 2 — REFACTOR DEL PROMPT: split SUMIN_SYSTEM en CORE + MODULES.
#
# Daniel reportó (jun-2026, audit v1→v29.5) que el prompt creció a ~10K tokens
# y el modelo no estaba siguiendo todas las reglas. Análisis:
#   - 42,715 chars / 787 líneas / ~10,678 tokens
#   - 9 secciones numeradas + bloques de boquillas/MIG difusor/sistemas Miller
#   - Cada conversación necesita solo 1-2 secciones de producto, pero estamos
#     mandando las 9 en cada turno.
#
# Solución: parsear el prompt al cargar el módulo, separar el CORE (siempre se
# manda) de los MODULOS DE PRODUCTO (se inyectan según contexto del mensaje).
# Reduce el prompt promedio en ~50% sin tocar el contenido — el prompt sigue
# siendo el mismo source-of-truth en un solo lugar.
# ════════════════════════════════════════════════════════════════════════════

# Markers: cada módulo arranca con uno de estos substrings y termina cuando
# arranca el siguiente módulo. El CORE es todo lo que NO está entre módulos
# (header de identidad, anti-patterns, ejemplos de estilo, city rule, política
# de privacidad, equivalencias generales — universal).
_MODULE_MARKERS: dict[str, str] = {
    "electrodos":    "2. ELECTRODOS:",
    "caretas":       "3. CARETAS / EQUIPO DE PROTECCIÓN",
    "microalambre":  "4. MICROALAMBRE / ALAMBRE MIG",
    "varillas":      "5. VARILLAS",
    "oxicorte":      "6. OXICORTE / EQUIPO DE GAS",
    "antorchas":     "7. ANTORCHAS",
    "boquillas":     "A) BOQUILLA PARA SOLDAR",
    "mig_difusor":   "PARA MIG (y SOLO MIG)",
    "sistemas_mig":  "Sistema 1 — MILLER serie 169",
}

# El módulo termina cuando arranca el siguiente — esto define el orden:
_MODULE_ORDER = [
    "electrodos", "caretas", "microalambre", "varillas",
    "oxicorte", "antorchas", "boquillas", "mig_difusor", "sistemas_mig",
]


def _parse_sumin_modules(prompt: str) -> tuple[str, dict[str, str]]:
    """Slice SUMIN_SYSTEM into (core, {module_name: text}) at runtime.

    Logic:
      - For each module marker, find its offset in `prompt`.
      - Module body = text from marker_offset to next_marker_offset (or end).
      - CORE = text with all module bodies stitched out + replaced by an empty
        marker. Importantly we keep the prompt's introductory header and the
        sections AFTER 'sistemas_mig' (consumibles redirect, zoho notes, discos,
        equivalencias) because those are universal.

    Returns:
      core_text:    the slimmed prompt always sent.
      modules_dict: name → text block (each starts with its marker).
    """
    offsets: list[tuple[str, int]] = []
    for name in _MODULE_ORDER:
        marker = _MODULE_MARKERS[name]
        idx = prompt.find(marker)
        if idx < 0:
            log_action("PromptRefactor", "marker_not_found",
                       f"{name}: '{marker[:40]}'")
            continue
        offsets.append((name, idx))
    offsets.sort(key=lambda x: x[1])

    if not offsets:
        return prompt, {}

    modules: dict[str, str] = {}
    # The CORE has two parts: BEFORE the first module, and AFTER the last
    # module (universal sections like consumibles redirect, zoho notes, discos).
    first_idx = offsets[0][1]
    core_head = prompt[:first_idx].rstrip() + "\n\n"

    # Each module = [marker_idx, next_marker_idx) — last one ends at the end of
    # the "sistemas_mig" block which is followed by universal sections.
    for i, (name, start) in enumerate(offsets):
        end = offsets[i + 1][1] if i + 1 < len(offsets) else None
        if end is None:
            # The last marker is 'sistemas_mig'. The universal tail starts at
            # the next standalone '═══' divider after sistemas_mig.
            tail_search = prompt.find("\n═══", start)
            end = tail_search if tail_search > 0 else len(prompt)
        modules[name] = prompt[start:end].rstrip() + "\n"

    # CORE tail = everything after the last module's end.
    last_end = offsets[-1][1]
    tail_start = prompt.find("\n═══", last_end)
    if tail_start < 0:
        tail_start = len(prompt)
    core_tail = prompt[tail_start:].lstrip("\n")

    core = core_head + core_tail
    return core, modules


_SUMIN_CORE: str = ""
_SUMIN_MODULES: dict[str, str] = {}


def _init_sumin_modules() -> None:
    """Initialize CORE + MODULES at import time. Idempotent."""
    global _SUMIN_CORE, _SUMIN_MODULES
    if _SUMIN_CORE and _SUMIN_MODULES:
        return
    core, mods = _parse_sumin_modules(SUMIN_SYSTEM)
    _SUMIN_CORE = core
    _SUMIN_MODULES = mods
    log_action("PromptRefactor", "modules_initialized",
               f"core={len(core)} chars, modules={len(mods)} "
               f"({sum(len(v) for v in mods.values())} chars total)")


# ─── MODULE SELECTION HEURISTICS ─────────────────────────────────────────────
# Each module is triggered by substrings appearing in the customer message OR
# the last 4 messages of history. We intentionally err on the side of INCLUDING
# more modules — false positives just add tokens; false negatives lose info.

_MODULE_TRIGGERS: dict[str, tuple[str, ...]] = {
    "electrodos": (
        "electrodo", "electrodos", "6010", "6011", "6013", "7014", "7018",
        "7024", "8018", "9018", "11018", "12018", "varilla soldar",
        "ni-55", "ni55", "ni-99", "ni99", "inconel", "nicrfe",
        "e308", "e309", "e316", "e310", "e312", "e6010", "e6011", "e7018",
        "everwear", "hardplus", "hard plus", "chrome carb", "chromecarb",
        "stick", "tungsteno", "tungsten",
        "hierro colado", "hierro dulce", "hardfacing",
    ),
    "caretas": (
        "careta", "caretas", "casco", "guante", "guantes", "chaqueta",
        "chaquetas", "delantal", "delantales", "epp", "protección", "proteccion",
        "panorámica", "panoramica", "pro 4.0", "pro4.0", "safecut sf",
        "máscara", "mascara", "escudo", "gorro",
        "vidrio", "vidrios",
    ),
    "microalambre": (
        "microalambre", "micro alambre", "mig ", " mig", "fluxcore",
        "flux cored", "fcaw", "gmaw",
        "er70s", "e71t", "er308l", "er309l", "er316l", "er4043", "er5356",
        "cobrizado", "cobriz",
        "0.030", "0.035", "0.045", "0.024", "0.040",
        "rollo", "rollos", "spool",
        "33 lbs", "33lbs", "11 lbs", "11lbs", "44 lbs", "44lbs",
        "0.6 mm", "0.8 mm", "0.9 mm", "1.0 mm", "1.2 mm",
        "0.6mm", "0.8mm", "0.9mm", "1.0mm", "1.2mm",
        "chromium", "600 ht", "600ht",
    ),
    "varillas": (
        "varilla", "varillas", "aporte", "soldadura autógena", "autogena",
        "tig",
    ),
    "oxicorte": (
        "oxicorte", "oxígeno", "oxigeno", "acetileno", "propano", "lpg",
        "regulador", "reguladores", "manómetro", "manometro", "manómetros",
        "manometros", "safecut", "victor", "esab cga", "cga",
        "gas natural", "gas mafe", "mapp",
    ),
    "antorchas": (
        "antorcha", "antorchas", "soplete", "sopletes", "torch",
        "kit oxicorte", "equipo oxicorte", "set oxicorte",
        "panasonic", "p80", "hypertherm", "lincoln tomahawk", "hugong", "texas",
        "miller", "binzel", "magnum",
    ),
    "boquillas": (
        "boquilla", "boquillas", "tip", "tips", "chiflo", "chiflos", "punta",
        "1-101", "1101", "gpn", "gpn-", "tobera", "toberas",
        "8-6230", "9-8210", "9-8215",  # plasma parts
        "plasma", "consumible", "consumibles",  # v32.4: regla de no revelar el modelo
    ),
    "mig_difusor": (
        "difusor", "difusores", "capuchón", "capuchon",
        "tobera mig", "tobera para mig",
        "169-", "kp2744",
    ),
    "sistemas_mig": (
        "miller serie 169", "magnum 200", "magnum 250", "mdx", "binzel",
        "serie hd", "m25", "m250",
    ),
}


def _select_relevant_modules(text: str, history: list | None = None) -> list[str]:
    """Pick the product modules that match the current turn's context.

    Looks at the customer message + last 4 messages. Returns the module names
    in canonical order (so the prompt always reads naturally).
    """
    if not _SUMIN_MODULES:
        _init_sumin_modules()
    history = history or []
    haystack_parts = [(text or "").lower()]
    for msg in history[-4:]:
        c = (msg.get("content") or "")
        if c:
            haystack_parts.append(c.lower())
    haystack = " ".join(haystack_parts)

    selected: list[str] = []
    for mod_name in _MODULE_ORDER:
        if mod_name not in _SUMIN_MODULES:
            continue
        triggers = _MODULE_TRIGGERS.get(mod_name, ())
        for trig in triggers:
            if trig in haystack:
                selected.append(mod_name)
                break
    return selected


def _build_sumin_system(text: str, history: list | None = None) -> str:
    """v30 — build the SUMIN system prompt for the current turn.

    Strategy:
      - Always include CORE (style + anti-patterns + city rule + privacy +
        zoho notes + universal equivalencias).
      - Add only the product modules whose triggers fired (electrodos,
        caretas, microalambre, etc.).
      - On EMPTY trigger match (e.g. greeting / off-topic), include nothing —
        the CORE still has the full identity + style guidelines.

    Returns a string identical in shape to SUMIN_SYSTEM but typically 40-60%
    shorter per turn. Daniel still maintains a single source-of-truth (the
    full SUMIN_SYSTEM constant); we just slice at runtime.
    """
    if not _SUMIN_MODULES:
        _init_sumin_modules()
    # Safety net: if parsing failed for any reason, fall back to the full prompt.
    if not _SUMIN_CORE or not _SUMIN_MODULES:
        return SUMIN_SYSTEM
    modules = _select_relevant_modules(text, history)
    parts = [_SUMIN_CORE]
    if modules:
        parts.append("\n━━━ MÓDULOS RELEVANTES PARA ESTE TURNO ━━━\n")
        for m in modules:
            parts.append(_SUMIN_MODULES[m])
            parts.append("\n")
    final = "".join(parts)
    if getattr(_LINE_TLS, "line", "") == "leads":
        final += LEADS_LINE_PROMPT
    log_action("PromptRefactor", "built_system",
               f"core={len(_SUMIN_CORE)} mods={len(modules)}/{len(_SUMIN_MODULES)} "
               f"final={len(final)} (was {len(SUMIN_SYSTEM)})")
    return final


SUMIN_KEYWORDS  = ['soldar', 'soldadura', 'electrodo', 'mig', 'careta', 'guante',
                   'chaqueta', 'alambre', 'oxicorte', 'sumin', 'epp', 'protección',
                   'delantal', 'escudo', 'varilla']
# NOTA: 'disco', 'lija', 'esmeril' fueron RETIRADOS de las keywords — SUMIN
# no maneja esos productos. Si el cliente pregunta por ellos, el bot debe
# decir explícitamente que SUMIN no los maneja y sugerir una ferretería.

# ─── PRODUCT IMAGES (v28.3 — expandido a 24 categorías) ──────────────────────
# Generado por scan del repo (DanielPrado00/sumin-wa-bot/images/*). Cada
# categoría tiene hasta 4 fotos, priorizando nombres descriptivos (Pro40_*,
# Delantal_AA_*) sobre IDs numéricos genéricos (770Axxxx, P136xxxx). Daniel
# reportó (jun-2026) que el bot no estaba mandando fotos cuando el cliente las
# pedía — la causa era que PRODUCT_IMAGES solo tenía 7 categorías cableadas
# de las 24 disponibles en el repo. Esta versión cubre todas.
PRODUCT_IMAGES: dict[str, list[str]] = {
    "almohadilla": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/almohadilla/770A0408.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/almohadilla/770A0409.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/almohadilla/770A9886.jpg",
    ],
    "antorcha_miller": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_miler/770A9718.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_miler/770A9724.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_miler/770A9730.jpg",
    ],
    "antorcha_wp26": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_wp26/770A9328.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_wp26/770A9331.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_wp26/770A9333.jpg",
    ],
    "antorchas_mfa": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorchas_mfa/770A9514.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorchas_mfa/770A9586.jpg",
    ],
    "bolso_electrodos": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/bolso_electrodos/770A0369.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/bolso_electrodos/770A0384.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/bolso_electrodos/770A9842.jpg",
    ],
    "boquillas": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/boquillas/770A9449.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/boquillas/770A9450.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/boquillas/770A9454.jpg",
    ],
    "caretas": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/caretas/Pano56_DeLado.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/caretas/Pano56_Frontal.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/caretas/Pro40_Frontal.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/caretas/Pro40_Lateral.jpg",
    ],
    "chaqueta": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/chaqueta/Chaqueta_AA.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/chaqueta/P1362915.jpg",
    ],
    "chisperos": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/chisperos/770A9304.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/chisperos/770A9308.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/chisperos/770A9310.jpg",
    ],
    "conectores": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/conectores/770A9312.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/conectores/770A9315.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/conectores/770A9316.jpg",
    ],
    "delantal": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/delantal/Delantal_AA_Frontal.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/delantal/Delantal_AA_Lateral.jpg",
    ],
    "gafas": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/gafas/770A0195.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/gafas/770A0199.jpg",
    ],
    "gorros": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/gorros/P1362862.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/gorros/P1362864.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/gorros/P1362870.jpg",
    ],
    "guantes": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/guantes/HeatProtection14_Lateral.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/guantes/HeatProtection14_Palma.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/guantes/HeatProtection18_Lateral.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/guantes/HeatProtection18_Palma.jpg",
    ],
    "mangas": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/mangas/P1362833.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/mangas/P1362844.jpg",
    ],
    "manguera_argon": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/manguera_argon/770A9710.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/manguera_argon/770A9713.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/manguera_argon/770A9822.jpg",
    ],
    "manta_soldadura": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/manta_soldadura/770A0340.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/manta_soldadura/770A0342.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/manta_soldadura/770A0345.jpg",
    ],
    "polo_tierra": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/polo_tierra/tenaza.jpg",
    ],
    "porta_electrodos": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/porta_electrodos/770A9675.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/porta_electrodos/770A9698.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/porta_electrodos/770A9914.jpg",
    ],
    "reguladores": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/reguladores/770A9630.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/reguladores/770A9637.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/reguladores/770A9865.jpg",
    ],
    "respiradores": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/respiradores/P1362769.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/respiradores/P1362779.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/respiradores/P1362787.jpg",
    ],
    "tiza": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/tiza/770A9589.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/tiza/770A9590.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/tiza/770A9615.jpg",
    ],
    "toberas_mig": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/toberas_mig/770A9396.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/toberas_mig/770A9410.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/toberas_mig/770A9413.jpg",
    ],
    "oxicorte": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/Antorcha_SafeCut_CA460_WH450FC.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/Reguladores_SafeCut450.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/SafeCut450_Completo1.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/SafeCut450_Completo2.jpg",
    ],
    # Aliases para retro-compatibilidad con el código viejo del bot:
    "antorchas": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/Antorcha_SafeCut_CA460_WH450FC.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_miler/770A9718.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/antorcha_wp26/770A9328.jpg",
    ],
    "equipo_oxicorte": [
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/SafeCut450_Completo1.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/SafeCut450_Completo2.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/Antorcha_SafeCut_CA460_WH450FC.jpg",
        "https://raw.githubusercontent.com/DanielPrado00/sumin-wa-bot/main/images/oxicorte/Reguladores_SafeCut450.jpg",
    ],
}

PHOTO_KEYWORDS = ["foto", "fotos", "imagen", "imágen", "ver", "manda", "mandame",
                  "mándame", "muéstrame", "muestrame", "como es", "cómo es", "pic", "picture"]

ELECTRODE_REDIRECT_PHONE = "+504 3334-0477"

def detect_photo_request(text: str) -> str | None:
    text_lower = text.lower()
    if not any(w in text_lower for w in PHOTO_KEYWORDS):
        return None
    product_map = {
        "careta":      "caretas",
        "caretas":     "caretas",
        "casco":       "caretas",
        "guante":      "guantes",
        "guantes":     "guantes",
        "chaqueta":    "chaqueta",
        "delantal":    "delantal",
        "gafa":        "gafas",
        "gafas":       "gafas",
        "anteojos":    "gafas",
        "chispero":    "chisperos",
        "chisperos":   "chisperos",
        "boquilla":    "boquillas",
        "boquillas":   "boquillas",
        "tobera":      "toberas_mig",
        "toberas":     "toberas_mig",
        "manguera":    "manguera_argon",
        "regulador":   "reguladores",
        "antorcha":    "antorchas",
        "respirador":  "respiradores",
        "manga":       "mangas",
        "mangas":      "mangas",
        "kit":         "equipo_oxicorte",
        "oxicorte":    "equipo_oxicorte",
    }
    for keyword, img_key in product_map.items():
        if keyword in text_lower:
            return img_key
    return None

def download_github_image(raw_url: str) -> bytes:
    try:
        r = httpx.get(
            raw_url,
            headers={"Authorization": f"token {GITHUB_TOKEN}"},
            timeout=20,
            follow_redirects=True,
        )
        if r.status_code == 200:
            return r.content
        log_action("PhotoAgent", "github_download_error", f"status={r.status_code} url={raw_url[:80]}")
    except Exception as e:
        log_action("PhotoAgent", "github_download_exc", str(e))
    return b""

def send_product_photos(to: str, product_key: str) -> bool:
    if "electrodo" in product_key or "electrode" in product_key:
        wa_send(to, f"Para fotos de electrodos puede comunicarse al {ELECTRODE_REDIRECT_PHONE} 📞")
        return True
    urls = PRODUCT_IMAGES.get(product_key, [])
    if not urls:
        return False
    caption_map = {
        "caretas":        "Caretas para soldadura — SUMIN",
        "guantes":        "Guantes de cuero para soldadura — SUMIN",
        "chaqueta":       "Chaqueta de cuero para soldadura — SUMIN",
        "delantal":       "Delantal de cuero — SUMIN",
        "gafas":          "Gafas para soldar — SUMIN",
        "chisperos":      "Chisperos — SUMIN",
        "boquillas":      "Boquillas — SUMIN",
        "toberas_mig":    "Toberas para MIG — SUMIN",
        "manguera_argon": "Manguera para argón — SUMIN",
        "reguladores":    "Reguladores — SUMIN",
        "antorchas":      "Antorchas — SUMIN",
        "respiradores":   "Respiradores — SUMIN",
        "mangas":         "Mangas para soldador — SUMIN",
        "equipo_oxicorte":"Equipo de oxicorte — SUMIN",
    }
    caption = caption_map.get(product_key, "SUMIN — Suministros Internacionales HN")
    sent = 0
    for raw_url in urls[:7]:
        filename = raw_url.split("/")[-1]
        img_bytes = download_github_image(raw_url)
        if not img_bytes:
            log_action("PhotoAgent", "skip_empty", filename)
            continue
        media_id = wa_upload_media(img_bytes, "image/jpeg", filename, to=to)
        if not media_id:
            log_action("PhotoAgent", "upload_failed", filename)
            continue
        body = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "image",
            "image": {"id": media_id, "caption": caption if sent == 0 else ""},
        }
        if (_wa_post(to, body) or {}).get("messages"):
            sent += 1
        time.sleep(0.5)
    log_action("PhotoAgent", "sent_photos", f"{product_key}: {sent} fotos → {to}")
    return sent > 0

# ─── HELPERS ─────────────────────────────────────────────────────────────────
# v32.4: varios mensajes se procesan en hilos distintos y cada uno cargaba TODO
# el estado al empezar y lo reescribía entero al terminar: el último en guardar
# borraba lo que otro había escrito en medio (así se perdió el 11-dic un
# intercambio completo del chat de Daniel). Ahora save_state relee el archivo y
# aplica SOLO lo que este hilo cambió desde su load_state.
_STATE_LOCK = threading.RLock()
_STATE_TLS = threading.local()
_STATE_SECTIONS = ("conversations", "conv_meta")


def _state_dump(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)


def _state_fingerprint(state: dict) -> dict:
    fp = {sec: {k: _state_dump(v) for k, v in (state.get(sec) or {}).items()}
          for sec in _STATE_SECTIONS}
    fp["_rest"] = {k: _state_dump(v) for k, v in state.items()
                   if k not in _STATE_SECTIONS}
    return fp


def _merge_state(disk: dict, state: dict, fp: dict) -> dict:
    """Aplica sobre `disk` solo las claves que cambiaron en `state` respecto a `fp`."""
    for sec in _STATE_SECTIONS:
        cur = state.get(sec) or {}
        old = fp.get(sec) or {}
        dsec = disk.get(sec)
        if not isinstance(dsec, dict):
            dsec = disk[sec] = {}
        for k, v in cur.items():
            if old.get(k) != _state_dump(v):
                dsec[k] = v
        for k in old:
            if k not in cur:
                dsec.pop(k, None)
    rest = fp.get("_rest") or {}
    for k, v in state.items():
        if k not in _STATE_SECTIONS and rest.get(k) != _state_dump(v):
            disk[k] = v
    return disk


def _read_state_file():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return None


def load_state():
    with _STATE_LOCK:
        state = _read_state_file()
    if not isinstance(state, dict):
        state = {"orders": [], "conversations": {}, "conv_meta": {}}
    try:
        _STATE_TLS.base = (id(state), _state_fingerprint(state))
    except Exception:
        _STATE_TLS.base = None
    return state

def save_state(state):
    with _STATE_LOCK:
        base = getattr(_STATE_TLS, "base", None)
        mine = bool(base) and base[0] == id(state)
        out = state
        if mine:
            try:
                disk = _read_state_file()
                if isinstance(disk, dict):
                    out = _merge_state(disk, state, base[1])
            except Exception:
                out = state
        tmp = f"{STATE_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
        if mine:
            try:
                _STATE_TLS.base = (id(state), _state_fingerprint(state))
            except Exception:
                _STATE_TLS.base = None

def log_action(agent: str, action: str, detail: str):
    # Print to stdout so Render dashboard live-tail surfaces application events
    # (uvicorn captures stdout). Without this, only HTTP request lines appear
    # and we can't diagnose flow issues like "did normalize_query run?".
    try:
        print(f"[{agent}] {action}: {detail[:200]}", flush=True)
    except Exception:
        pass
    # Also persist to JSON file (legacy; survives restarts within same disk).
    try:
        logs = []
        try:
            with open(LOG_FILE) as f:
                logs = json.load(f)
        except:
            pass
        logs.append({
            "timestamp": datetime.now().isoformat(),
            "agent": agent,
            "action": action,
            "detail": detail[:200]
        })
        logs = logs[-200:]
        with open(LOG_FILE, "w") as f:
            json.dump(logs, f, indent=2, ensure_ascii=False)
    except:
        pass

# v28: TEST MODE infra — when /debug/chat is hit, we set _TEST_CAPTURE to
# a list and route wa_send through it instead of calling WhatsApp's API.
# Thread-local so concurrent /debug/chat requests don't cross-contaminate.
import threading
_TEST_STATE = threading.local()


def _is_test_mode() -> bool:
    return getattr(_TEST_STATE, "capture", None) is not None


# ─── v32.5: ENRUTAMIENTO POR LÍNEA ───────────────────────────────────────────
# Cada mensaje sale por la línea por la que escribió ese cliente la última vez
# (88402536 = bot, 33340477 = WhatsApp de Daniel en coexistencia). Lo que va a
# un número AUTORIZADO (Daniel y equipo) sale SIEMPRE por la línea del bot.
_LINE_TLS = threading.local()          # línea del mensaje que procesa este hilo
LEADS_FILE = "leads_line.json"
_LEADS_LOCK = threading.RLock()
_LEADS: dict = {}                      # {"line": {phone: iso}, "conv": {...}, "sent_ids": [...]}


def _leads_db() -> dict:
    with _LEADS_LOCK:
        if not _LEADS:
            try:
                with open(LEADS_FILE) as f:
                    _LEADS.update(json.load(f))
            except Exception:
                pass
            _LEADS.setdefault("line", {})
            _LEADS.setdefault("conv", {})
            _LEADS.setdefault("sent_ids", [])
        return _LEADS


def _leads_save() -> None:
    with _LEADS_LOCK:
        try:
            tmp = f"{LEADS_FILE}.tmp"
            with open(tmp, "w") as f:
                json.dump(_leads_db(), f, ensure_ascii=False)
            os.replace(tmp, LEADS_FILE)
        except Exception as e:
            log_action("Leads", "save_error", str(e)[:120])


def _wa_line_name(to: str) -> str:
    digits = re.sub(r"\D", "", to or "")
    if not LEADS_PHONE_NUMBER_ID or digits in AUTHORIZED_NUMBERS:
        return "main"
    return "leads" if digits in _leads_db()["line"] else "main"


def _wa_line_for(to: str) -> tuple[str, str]:
    """(phone_number_id, token) de la línea por la que sale un mensaje a `to`."""
    if _wa_line_name(to) == "leads":
        return LEADS_PHONE_NUMBER_ID, (LEADS_WA_TOKEN or WA_TOKEN)
    return PHONE_NUMBER_ID, WA_TOKEN


def _wa_post(to: str, body: dict) -> dict:
    pnid, token = _wa_line_for(to)
    r = httpx.post(f"https://graph.facebook.com/v22.0/{pnid}/messages", json=body,
                   headers={"Authorization": f"Bearer {token}",
                            "Content-Type": "application/json"}, timeout=15)
    try:
        res = r.json()
    except Exception:
        res = {}
    if pnid == LEADS_PHONE_NUMBER_ID and pnid:
        # ids que mandó el bot por la línea de Daniel: si Meta los devuelve como
        # 'eco', no cuentan como que Daniel contestó.
        try:
            with _LEADS_LOCK:
                ids = _leads_db()["sent_ids"]
                ids.extend(m.get("id") for m in res.get("messages", []) if m.get("id"))
                del ids[:-300]
        except Exception:
            pass
    return res


def wa_send(to: str, text: str):
    # v28: in test mode, capture the message instead of sending via WhatsApp API
    if _is_test_mode():
        _TEST_STATE.capture.append({"to": to, "text": text})
        log_action("WA_SEND", f"→ {to} [TEST_MODE]", text[:100])
        return {"messages": [{"id": "test-captured"}], "test_mode": True}

    body = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}}
    res = _wa_post(to, body)
    log_action("WA_SEND", f"→ {to}" + (" [L2]" if _wa_line_name(to) == "leads" else ""), text[:100])
    forward_to_console("outbound", to, "", text)
    return res

def wa_send_image_url(to: str, url: str, caption: str = ""):
    # v30.2: test mode → capturar en vez de mandar por WhatsApp.
    if _is_test_mode():
        _TEST_STATE.capture.append({"to": to, "text": f"[IMAGEN: {url}] {caption}".strip()})
        log_action("WA_SEND", f"image→{to} [TEST_MODE]", url[:80])
        return {"test_mode": True}
    body = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "image",
        "image": {"link": url, "caption": caption},
    }
    res = _wa_post(to, body)
    log_action("WA_SEND", f"image→{to}", url[:80])
    return res

def wa_forward_image(media_id: str, to: str):
    # v30.2: test mode → capturar en vez de mandar por WhatsApp.
    if _is_test_mode():
        _TEST_STATE.capture.append({"to": to, "text": f"[IMAGEN reenviada: {media_id}]"})
        return {"test_mode": True}
    # v32.5: una foto que llegó por la línea de leads se reenvía (a Daniel) por
    # la línea del bot: el id de media es de la otra línea → bajar y resubir.
    if LEADS_PHONE_NUMBER_ID and getattr(_LINE_TLS, "line", "") == "leads" \
            and _wa_line_name(to) != "leads":
        try:
            img = wa_download_image(media_id)
            new_id = wa_upload_media(img, "image/jpeg", "foto_cliente.jpg", to=to) if img else None
            if new_id:
                media_id = new_id
        except Exception as e:
            log_action("WA_SEND", "forward_reupload_error", str(e)[:120])
    body = {"messaging_product": "whatsapp", "to": to, "type": "image", "image": {"id": media_id}}
    return _wa_post(to, body)

def wa_download_image(media_id: str) -> bytes:
    headers = {"Authorization": f"Bearer {WA_TOKEN}"}
    r = httpx.get(f"https://graph.facebook.com/v22.0/{media_id}", headers=headers, timeout=15)
    media_url = r.json().get("url", "")
    if not media_url:
        return b""
    r2 = httpx.get(media_url, headers=headers, timeout=30)
    return r2.content


# Audio download is functionally identical to image — just an alias for clarity.
wa_download_audio = wa_download_image


def wa_send_interactive_list(
    to: str,
    body_text: str,
    button_label: str,
    sections: list[dict],
    header_text: str | None = None,
    footer_text: str | None = None,
) -> dict:
    """Send a WhatsApp interactive list message.

    `sections` is a list of {"title": str, "rows": [{"id": str, "title": str, "description": str?}]}.
    WhatsApp limits: button title ≤ 20 chars, row title ≤ 24 chars, row description ≤ 72 chars,
    up to 10 rows total across all sections.
    """
    interactive = {
        "type": "list",
        "body": {"text": body_text[:1024]},
        "action": {"button": button_label[:20], "sections": sections},
    }
    if header_text:
        interactive["header"] = {"type": "text", "text": header_text[:60]}
    if footer_text:
        interactive["footer"] = {"text": footer_text[:60]}
    body = {"messaging_product": "whatsapp", "to": to, "type": "interactive", "interactive": interactive}
    res = _wa_post(to, body)
    log_action("WA_SEND", f"interactive_list→{to}", button_label)
    forward_to_console("outbound", to, "", body_text)
    return res


def transcribe_audio_whisper(audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
    """Transcribe a WhatsApp voice note via OpenAI Whisper. Returns "" on failure.

    WhatsApp delivers voice notes as audio/ogg (Opus codec). Whisper handles this
    format natively, no preprocessing required. Cost: ~$0.006/minute.
    Requires OPENAI_API_KEY env var (set in Render).
    """
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        log_action("Whisper", "missing_api_key", "OPENAI_API_KEY not set")
        return ""
    if not audio_bytes:
        return ""
    # Pick a sensible filename suffix matching the mime type so Whisper auto-detects
    suffix = ".ogg"
    if "mp4" in mime_type or "m4a" in mime_type:
        suffix = ".m4a"
    elif "mpeg" in mime_type or "mp3" in mime_type:
        suffix = ".mp3"
    elif "wav" in mime_type:
        suffix = ".wav"
    elif "webm" in mime_type:
        suffix = ".webm"
    try:
        files = {"file": (f"audio{suffix}", audio_bytes, mime_type)}
        data  = {
            "model": "whisper-1", "language": "es",
            # v30.8: glosario SUMIN como contexto — sesga la transcripción
            # hacia fracciones escritas (1/8, 3/32) y vocabulario del rubro.
            "prompt": ("Pedido de soldadura SUMIN Honduras: electrodo 6011, 6013, "
                       "7018, 7024, NI-99, 308-16, 309-16, 312, 316-16, 308L, Chrome Carb "
                       "TH60, Tensile Weld, tungsteno TIG, microalambre ER70S-6 0.035, "
                       "E71T-GS, E71T-1C/1M, ER5356, ER4043, bronce revestido, SafeCut "
                       "Defender, spray penetrante, revelador, chaqueta talla XL, "
                       "varilla de aporte, diámetros 1/16, 5/64, 3/32, 1/8, 5/32, "
                       "3/16, 7/32, 1/4, 5/16, 3/8; libras, rollo de 2 lbs, 10 lbs, "
                       "11 lbs, 33 lbs, caja de 10 libras, caja de 50 libras, "
                       "cotización, flete, Expreco, consumidor final."),
        }
        r = httpx.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            files=files,
            data=data,
            timeout=60,
        )
        if r.status_code == 200:
            text = (r.json().get("text") or "").strip()
            log_action("Whisper", "transcribed", text[:120])
            return text
        log_action("Whisper", "error", f"status={r.status_code} body={r.text[:200]}")
    except Exception as e:
        log_action("Whisper", "exception", str(e)[:200])
    return ""

def is_comprobante(image_bytes: bytes, mime_type: str = "image/jpeg") -> bool:
    b64 = base64.standard_b64encode(image_bytes).decode()
    msg = claude.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=50,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": b64}},
            {"type": "text", "text": "¿Esta imagen es un comprobante/recibo de transferencia bancaria o pago? Responde SOLO 'SI' o 'NO'."}
        ]}]
    )
    return msg.content[0].text.strip().upper() == "SI"

def identify_product(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    """v30: Opus 4.6 for vision-over-catalog. Para identificar productos en
    fotos del cliente y cruzar con el SUMIN_SYSTEM (saber si lo manejamos)
    Opus razona mucho mejor sobre las 10K líneas del prompt."""
    b64 = base64.standard_b64encode(image_bytes).decode()
    try:
        msg = claude.messages.create(
            model=SALES_BRAIN_MODEL,
            max_tokens=2500 if _is_adaptive_model(SALES_BRAIN_MODEL) else 400,
            system=SUMIN_SYSTEM,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": b64}},
                {"type": "text", "text": "Identifica qué producto de soldadura/EPP/oxicorte es este. Dame nombre técnico, especificaciones visibles y si lo manejamos en SUMIN."}
            ]}]
        )
    except Exception as e:
        log_action("VisionAgent", "opus_fallback_sonnet", str(e)[:200])
        msg = claude.messages.create(
            model=SALES_BRAIN_FALLBACK_MODEL,
            max_tokens=300,
            system=SUMIN_SYSTEM,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": b64}},
                {"type": "text", "text": "Identifica qué producto de soldadura/EPP/oxicorte es este. Dame nombre técnico, especificaciones visibles y si lo manejamos en SUMIN."}
            ]}]
        )
    return _first_text(msg) or getattr(msg.content[0], "text", "")


# v31.7: limpieza de transcripciones de Whisper ANTES de que el texto entre al
# pipeline (extractor Haiku, matcher, history). Casos reales 04-nov:
#   "NI99, de 1,8, 44 libras ... 308, 116, de 1,16"  (fracciones con coma,
#       308L-16 partido) → cotización salió con cantidades inventadas
#   "Crown Car 532"  (Chrome Carb 5/32)
#   "Precio 309.80"  (309 1/8)
#   "ER70S-6 de 0.35" (0.035)
_COMMA_FRAC_PAIRS = {("1", "8"), ("1", "16"), ("1", "4"), ("3", "32"),
                     ("3", "16"), ("3", "8"), ("5", "32"), ("5", "16"),
                     ("5", "64"), ("7", "32"), ("7", "64")}


def _clean_transcript(text: str) -> str:
    if not text:
        return text
    out = text
    # "308, 116" / "309 116" → 308-16 (Whisper parte el "-16"). v32.2: SIN L —
    # antes se le agregaba una L que Daniel no había dicho.
    out = re.sub(r"\b(308|309|316)\s*,?\s*1?16\b", r"\1-16", out)
    # fracciones con coma o punto: "de 1,8" → "de 1/8" (solo pares del set
    # cerrado de fracciones SUMIN; nunca "0,9 mm" ni "1,2 mm")
    def _frac(m):
        a, b = m.group(1), m.group(2)
        return f"{a}/{b}" if (a, b) in _COMMA_FRAC_PAIRS else m.group(0)
    out = re.sub(r"\b(\d)\s*[.,]\s*(\d{1,2})\b(?!\s*(?:mm|lbs?|libras?))", _frac, out)
    # "309.80" → "309 1/8" ("...y un octavo" oído como decimal .80); tras el
    # paso anterior "1,8"→"1/8" ya no aplica a estos
    out = re.sub(r"\b(\d{3,4})\.80\b", r"\1 1/8", out)
    # diámetros de microalambre mal oídos: 0.35→0.035, 0.45→0.045, 0.30→0.030
    out = re.sub(r"\b0\.(35|45|30)\b", lambda m: f"0.0{m.group(1)[:2]}", out)
    # v31.9 — variantes reales de la semana 17–24 nov:
    out = out.replace("\u2044", "/")                          # "1⁄8" (barra de fracción)
    # "de 1 1 8vo" / "de 1 1 8" / "1 1/8" → 1/8 ("un octavo" oído como dígitos)
    out = re.sub(r"\b1\s+1\s*/?\s*8(?:vo)?\b", "1/8", out)
    out = re.sub(r"\b1\s+8vo\b", "1/8", out)
    out = re.sub(r"\b(?:un|1|en)\s+octavo\b", "1/8", out, flags=re.IGNORECASE)
    # "de 332" / "de 532" / "de 732" → 3/32, 5/32, 7/32
    out = re.sub(r"\bde\s+([357])32\b", r"de \1/32", out)
    # nombres mal oídos
    out = re.sub(r"\brobles\b", "rollos", out, flags=re.IGNORECASE)
    out = re.sub(r"\s*,?\s*pleca\s+", "/", out, flags=re.IGNORECASE)   # E71T-1C pleca 1M
    out = re.sub(r"\btensil\b", "Tensile", out, flags=re.IGNORECASE)
    out = re.sub(r"\bsafe\s?coo?t\b", "SafeCut", out, flags=re.IGNORECASE)
    out = re.sub(r"\bER\s?53-56\b", "ER5356", out, flags=re.IGNORECASE)
    out = re.sub(r"\b40-43\b", "4043", out)
    out = re.sub(r"\bSOHO\b", "Zoho", out)
    # "Crown Car" → Chrome Carb; "Chrome Carb 532" → "Chrome Carb 5/32"
    out = re.sub(r"\bcrown\s+car[br]?\b", "Chrome Carb", out, flags=re.IGNORECASE)
    out = re.sub(r"\b(chrome\s*car[br]\w*)\s+(5)(32)\b", r"\1 5/32", out,
                 flags=re.IGNORECASE)
    # v32.4 — errores reales 9–11 dic:
    # "Daniel Paraíso" / "Danli el Paraíso" → Danlí, El Paraíso (ciudad, depto.)
    out = re.sub(r"\b(?:Daniel|Danl[ií])\s*,?\s+(?:el\s+)?Para[ií]so\b",
                 "Danlí, El Paraíso", out, flags=re.IGNORECASE)
    # "Spulgun" / "Spoolcon" / "spul gan" → Spoolgun
    out = re.sub(r"\bsp(?:u|oo)l\s?(?:gun|gan|con|can)\b", "Spoolgun", out,
                 flags=re.IGNORECASE)
    # "Pio 80" / "pe 80" → P80 (antorcha de plasma)
    out = re.sub(r"\b(?:p[ií]o|pe)\s?80\b", "P80", out, flags=re.IGNORECASE)
    if out != text:
        log_action("Whisper", "transcript_cleaned", out[:120])
    return out


def try_extract_order_from_image(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict | None:
    """Inspect an image and try to extract a structured order list.

    Returns a dict with shape:
      {
        "is_order_list": bool,
        "items":    [{"quantity": float, "unit": str, "product": str}, ...],
        "excluded": [{"quantity": float, "unit": str, "product": str, "reason": str}, ...]
      }
    Returns None if the image clearly isn't an order list, or on parse error.

    "Order list" means: a structured list of multiple welding products with quantities —
    handwritten purchase orders, screenshots of order lists, typed lists, invoices, etc.
    A photo of a single loose product (one electrode, one disc) is NOT an order list.

    Exclusion detection: lines that are crossed out, marked "no comprar" / "X" /
    "S/STOCK" / "fuera de stock", or have a check ✓ next to them (already ordered).
    """
    b64 = base64.standard_b64encode(image_bytes).decode()
    extraction_prompt = (
        "Eres un extractor de items de pedidos para SUMIN (ferretería de soldadura, "
        "Honduras). Mirá la imagen y respondé EN JSON puro, sin texto antes ni después, "
        "sin bloques de código markdown.\n\n"
        "Schema:\n"
        "{\n"
        '  "is_order_list": true|false,\n'
        '  "customer_name": "<empresa o persona que PIDE (membrete, firma, remitente '
        'del correo); \'\' si no se ve>",\n'
        '  "items":    [{"quantity": <num>, "unit": "lb"|"und"|"caja"|"rollo"|"kg"|"", '
        '"product": "<descripción>"}],\n'
        '  "excluded": [{"quantity": <num>, "unit": <str>, "product": <str>, '
        '"reason": "tachado"|"no comprar"|"sin stock"|"ya pedido"}]\n'
        "}\n\n"
        "is_order_list es TRUE solo si la imagen es una lista estructurada con varias "
        "filas de productos + cantidades (solicitud de compra, lista a mano, screenshot "
        "de pedido, factura, requisición, etc). Para foto de un producto suelto: "
        "is_order_list = false, items = [], excluded = [].\n\n"
        "EXCLUSIONES — poné el item en `excluded` si:\n"
        "- la línea está tachada (línea horizontal sobre el texto),\n"
        "- al lado dice 'no comprar', 'no', 'X', 'cancelar', 'omitir',\n"
        "- al lado dice 'S/STOCK', 'sin stock', 'fuera de stock', 'no hay',\n"
        "- tiene un check ✓ que indica 'ya pedido / ya entregado'.\n\n"
        "PRODUCTOS típicos: electrodos (6011, 6013, 7018, 309-16, 7018-1, 7024, "
        "INCONEL/E NiCrFe-3, electrodo 800, tungsteno TIG), alambre MIG/TIG, varillas, "
        "caretas, guantes, gas. Si una línea es ambigua, igual ponela "
        "en items con el texto que mejor leas + agregale ' [verificar]' al final del product.\n\n"
        "⛔ SUMIN NO MANEJA — si aparece en la lista, ponelo en `excluded` con "
        "motivo='SUMIN no maneja': discos abrasivos, discos de corte, discos "
        "flap/lija, esmeril, piedras de afilar. Estos son productos de ferretería "
        "general que SUMIN no vende — no ofrecer ni intentar cotizar.\n"
        "🔁 EQUIVALENCIAS DE NOMBRES (mapeá al nombre que SUMIN usa):\n"
        "  • 'INCONEL', 'inconel 182', 'inconel 82' → 'electrodo NiCrFe-3' (es el mismo "
        "    consumible bajo el nombre AWS — SUMIN lo factura como NiCrFe-3).\n"
        "  • 'electrodo 800', 'E800' → 'electrodo NiCrFe-3' también, mismo material.\n\n"
        "━━━ FRACCIONES DE ELECTRODO (CRÍTICO) ━━━\n"
        "En SUMIN las fracciones de electrodo son SIEMPRE una de este set cerrado:\n"
        "  1/16, 5/64, 3/32, 1/8, 5/32, 3/16, 7/32, 1/4, 5/16, 3/8\n"
        "En manuscrita la letra 'G' o el dígito '8' se confunden con la fracción '1/8'. "
        "El '32' a veces se lee como '52' o '5z'. Si ves algo como '7/G', '8/G', '7/8', "
        "'1/G' al lado de un electrodo, en el 95% de los casos es '1/8'. Si ves '5/52' o "
        "'3/52' es probablemente '5/32' o '3/32'. NUNCA devuelvas una fracción que no "
        "esté en el set cerrado de arriba — si dudás, elegí la más común (1/8 para "
        "6011/7018/309-16, 3/32 para tungsteno) y agregá ' [verificar]' al final del product.\n"
        "Eso es para fracciones ILEGIBLES. Si la línea directamente NO trae "
        "diámetro/fracción para un electrodo, varilla o tungsteno, NO lo inventes: "
        "dejá el product sin fracción y agregale ' [sin diametro]' al final.\n\n"
        "Si quantity no se ve, usá 1. Si la unidad no se ve, dejala como cadena vacía."
    )
    try:
        msg = claude.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1500,
            system="Sos un extractor estructurado. Devolvés exclusivamente JSON puro.",
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": b64}},
                {"type": "text", "text": extraction_prompt},
            ]}],
        )
        raw = msg.content[0].text.strip()
        # Tolerate ```json ... ``` wrappers in case the model adds them despite instructions
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
        data = json.loads(raw)
    except Exception as e:
        log_action("VisionAgent", "extract_order_parse_error", str(e)[:200])
        return None

    if not isinstance(data, dict) or not data.get("is_order_list"):
        return None
    items = [it for it in (data.get("items") or []) if it.get("product")]
    excluded = data.get("excluded") or []
    if not items:
        return None
    return {"is_order_list": True, "items": items, "excluded": excluded,
            "customer_name": (data.get("customer_name") or "").strip()}

def detect_city(text: str) -> str | None:
    t = text.lower()
    if any(k in t for k in ['san pedro', 'sps', 'sampedro', 'pedro sula']):
        return 'San Pedro Sula'
    if any(k in t for k in ['tegucigalpa', 'tegu', 'comayagüela', 'comayaguela', 'tegus']):
        return 'Tegucigalpa'
    return None

def bot_asked_city(response: str) -> bool:
    """Detect if the bot's response contains a question asking for the customer's city."""
    r = response.lower()
    # Typical phrasing includes both cities + a question mark
    has_both = ("san pedro" in r or "sps" in r) and ("tegucigalpa" in r or "tegu" in r)
    has_question = "?" in response or "¿" in response
    # Also catch standalone "dónde está" / "de dónde nos escribe"
    asks_location = any(p in r for p in [
        "¿dónde está", "de dónde nos escribe", "de dónde es",
        "¿está en san pedro", "está en san pedro o tegucigalpa"
    ])
    return (has_both and has_question) or asks_location

# v32.0 (dic-2026): cerebro Opus 4.6 → Opus 5.5. Los modelos 4.7+/5.x usan
# thinking ADAPTATIVO (thinking type 'enabled' devuelve 400) y la profundidad
# se controla con output_config.effort. Cadena de respaldo automática: si el
# modelo nuevo falla (id no habilitado, rate limit, parámetro rechazado) cae
# al anterior conocido-bueno y lo deja en enfriamiento 10 min.
# Ambos se pueden cambiar desde Render (Environment) sin tocar código.
SALES_BRAIN_MODEL = os.environ.get("SALES_BRAIN_MODEL", "claude-opus-5-5")
SALES_BRAIN_FALLBACK_MODEL = "claude-opus-4-6"     # anterior, conocido-bueno
SALES_BRAIN_LAST_RESORT_MODEL = "claude-sonnet-4-6"
AGENT_BRAIN_MODEL = os.environ.get("AGENT_BRAIN_MODEL", "claude-opus-5-5")
_MODEL_COOLDOWN: dict = {}


def _is_adaptive_model(model: str) -> bool:
    """True para Claude 4.7+ / 5.x (thinking adaptativo siempre encendido)."""
    nums = [int(t) for t in (model or "").split("-") if t.isdigit() and len(t) <= 2]
    if not nums:
        return False
    major, minor = nums[0], (nums[1] if len(nums) > 1 else 0)
    return (major, minor) >= (4, 7)


def _brain_call(model: str, *, system, messages, max_tokens: int = 5500,
                tools=None, effort: str = "high", budget: int = 4000,
                thinking: bool = True):
    """Una llamada al cerebro con los parámetros de thinking correctos para
    la generación del modelo."""
    kw = dict(model=model, system=system, messages=messages)
    if tools:
        kw["tools"] = tools
    if _is_adaptive_model(model):
        kw["max_tokens"] = max(max_tokens, 8000)   # el thinking cuenta dentro
        kw["thinking"] = {"type": "adaptive"}
        kw["output_config"] = {"effort": effort}
    elif thinking:
        kw["max_tokens"] = max_tokens
        kw["thinking"] = {"type": "enabled", "budget_tokens": budget}
    else:
        kw["max_tokens"] = max_tokens
    try:
        return claude.messages.create(**kw)
    except Exception as e:
        # Red de seguridad: si la API rechaza el bloque de thinking/effort de un
        # modelo adaptativo (cambian entre generaciones), reintentar una vez sin
        # ellos — en 5.x el thinking adaptativo viene encendido por defecto.
        if (_is_adaptive_model(model) and getattr(e, "status_code", None) == 400
                and re.search(r"thinking|output_config|effort", str(e), re.IGNORECASE)):
            log_action("Claude", f"retry_plain:{model}", str(e)[:160])
            kw.pop("thinking", None)
            kw.pop("output_config", None)
            return claude.messages.create(**kw)
        raise


def _brain_chain(models: list) -> list:
    """Modelos a intentar, sin repetidos y saltando los que están en
    enfriamiento (salvo que no quede ninguno)."""
    seen, out = set(), []
    for m in models:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    live = [m for m in out if _MODEL_COOLDOWN.get(m, 0) <= time.time()]
    return live or out[-1:]


def _brain_mark_failed(model: str, err: Exception) -> None:
    _MODEL_COOLDOWN[model] = time.time() + 600
    log_action("Claude", f"brain_error:{model}", str(err)[:200])


def _first_text(msg) -> str:
    parts = [b.text for b in (getattr(msg, "content", None) or [])
             if getattr(b, "type", None) == "text" and getattr(b, "text", "")]
    return "\n".join(parts).strip()


def claude_respond(system: str, conversation_history: list, new_message: str) -> str:
    """Respuesta del agente de ventas (clientes).

    v28.2 Sonnet 4.6 + thinking → v30 Opus 4.6 → v32.0 Opus 5.5 (thinking
    adaptativo, effort medium por latencia). Respaldo: Opus 4.6 con thinking
    → Sonnet 4.6 sin thinking como último recurso.
    """
    messages = conversation_history[-10:] + [{"role": "user", "content": new_message}]
    # v30.2: override de modelo para backtesting (solo se setea vía /debug/chat).
    _model_override = getattr(_TEST_STATE, "model_override", None)
    if _model_override:
        # Backtest: sin fallback — el error debe quedar visible.
        msg = _brain_call(_model_override, system=system, messages=messages,
                          effort="medium")
        log_action("Claude", f"brain_ok:{_model_override}", f"history_len={len(messages)}")
        return _first_text(msg)
    msg = None
    for model in _brain_chain([SALES_BRAIN_MODEL, SALES_BRAIN_FALLBACK_MODEL]):
        try:
            msg = _brain_call(model, system=system, messages=messages, effort="medium")
            log_action("Claude", f"brain_ok:{model}", f"history_len={len(messages)}")
            break
        except Exception as e:
            _brain_mark_failed(model, e)
    if msg is None:
        log_action("Claude", "thinking_fallback", SALES_BRAIN_LAST_RESORT_MODEL)
        msg = claude.messages.create(
            model=SALES_BRAIN_LAST_RESORT_MODEL, max_tokens=600,
            system=system, messages=messages,
        )
    return _first_text(msg)

def get_conv_meta(state: dict, conv_key: str) -> dict:
    if 'conv_meta' not in state:
        state['conv_meta'] = {}
    if conv_key not in state['conv_meta']:
        state['conv_meta'][conv_key] = {}
    return state['conv_meta'][conv_key]

# ─── ZOHO BOOKS INTEGRATION ──────────────────────────────────────────────────
_zoho_token_cache: dict = {"token": None, "expires": 0.0}
_zoho_catalog_cache: dict = {"items": [], "expires": 0.0}

def get_zoho_access_token() -> str | None:
    global _zoho_token_cache
    if not ZOHO_REFRESH_TOKEN:
        return None
    now = time.time()
    if _zoho_token_cache["token"] and now < _zoho_token_cache["expires"] - 60:
        return _zoho_token_cache["token"]
    try:
        r = httpx.post(
            "https://accounts.zoho.com/oauth/v2/token",
            data={
                "refresh_token": ZOHO_REFRESH_TOKEN,
                "client_id":     ZOHO_CLIENT_ID,
                "client_secret": ZOHO_CLIENT_SECRET,
                "grant_type":    "refresh_token",
            },
            timeout=10,
        )
        data = r.json()
        token = data.get("access_token")
        if token:
            _zoho_token_cache = {"token": token, "expires": now + data.get("expires_in", 3600)}
            log_action("ZohoAPI", "token_refreshed", "OK")
            return token
        log_action("ZohoAPI", "token_error", str(data))
    except Exception as e:
        log_action("ZohoAPI", "token_error", str(e))
    return None

def zoho_check_item(query: str) -> dict | None:
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return None
    try:
        r = httpx.get(
            "https://www.zohoapis.com/books/v3/items",
            params={
                "organization_id": ZOHO_ORG_ID,
                "search_text":     query,
                "filter_by":       "Status.Active",
            },
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            timeout=8,
        )
        items = r.json().get("items", [])
        if items:
            names = [i.get("item_name", "") for i in items[:4]]
            rate  = items[0].get("rate", 0.0)
            unit  = items[0].get("unit", "")
            log_action("ZohoAPI", "item_found", f"'{query}' → {names} rate={rate}")
            return {"found": True, "names": names, "rate": rate, "unit": unit}
        log_action("ZohoAPI", "item_not_found", f"'{query}' → 0 results")
        return {"found": False}
    except Exception as e:
        log_action("ZohoAPI", "search_error", str(e))
        return None

def fetch_zoho_catalog() -> list:
    global _zoho_catalog_cache
    now = time.time()
    if _zoho_catalog_cache["items"] and now < _zoho_catalog_cache["expires"]:
        return _zoho_catalog_cache["items"]
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return _zoho_catalog_cache["items"]
    all_items = []
    page = 1
    try:
        while True:
            r = httpx.get(
                "https://www.zohoapis.com/books/v3/items",
                params={
                    "organization_id": ZOHO_ORG_ID,
                    "filter_by": "Status.Active",
                    "page": page,
                    "per_page": 200,
                },
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                timeout=15,
            )
            data = r.json()
            items = data.get("items", [])
            if not items:
                break
            all_items.extend(items)
            if not data.get("page_context", {}).get("has_more_page", False):
                break
            page += 1
        _zoho_catalog_cache = {"items": all_items, "expires": now + 3600}
        log_action("ZohoAPI", "catalog_fetched", f"{len(all_items)} items, {page} pages")
        return all_items
    except Exception as e:
        log_action("ZohoAPI", "catalog_error", str(e))
        return _zoho_catalog_cache["items"]

def _normalize_unit(u: str) -> str:
    """Normalize unit strings so 'lb', 'lbs', 'LIBRA' all map to 'LB', etc."""
    if not u:
        return ""
    s = u.strip().upper().rstrip(".")
    if s in {"LB", "LBS", "LIBRA", "LIBRAS", "POUND", "POUNDS"}:
        return "LB"
    if s in {"UND", "UNID", "UNIDAD", "UNIDADES", "PZA", "PIEZA", "U"}:
        return "UND"
    if s in {"CAJA", "CJ", "BOX", "CAJAS"}:
        return "CAJA"
    if s in {"ROLLO", "ROLL", "ROLLOS"}:
        return "ROLLO"
    if s in {"KG", "KILO", "KILOS", "KILOGRAMO", "KILOGRAMOS"}:
        return "KG"
    if s in {"MT", "TON", "TONELADA", "TONELADAS", "TONELADA METRICA"}:
        return "MT"
    return s


# ════════════════════════════════════════════════════════════════════════════
# v30.1 — CONVERSIÓN DE UNIDADES (KG↔LB, CAJA→LB, MT→LB)
#
# Daniel reportó (jun-2026, caso Bryan Bonilla / Azunosa, EST-005237):
# cliente pidió 200/150/20 KG de electrodos, bot rechazó porque catálogo Zoho
# está en LB. PERO Zoho tiene tablas de conversión GLOBALES (no por SKU):
#   • 1 KG  = 2.20462 LB
#   • 1 MT  = 2200 LB (tonelada métrica)
#   • 1 CAJA = N LB (depende de la presentación: 10 LB típico, 50 LB para
#                    cajas grandes de electrodo)
#
# Estrategia v30.1:
#   - Cliente pide N KG → cotizar EN KG con rate = base_LB_rate × 2.20462
#     (NO convertir el quantity; mantener KG en el PDF — es lo que pidió)
#   - Cliente pide N CAJA de M LB → cotizar EN LB con quantity = N × M
#     (la caja NO va en el PDF como unidad — va el peso total en LB)
#   - Excepción "tiza" (144 und/caja): mantener CAJA en el PDF
#
# Fuente: cotización manual Daniel EST-005238 — seleccionó "KG" en dropdown
# Zoho y obtuvo rate 99.2079/KG sobre base 45/LB (× 2.20462 = 99.2079 ✓).
# ════════════════════════════════════════════════════════════════════════════

# Factor de conversión a LB (unidad base de la mayoría del catálogo SUMIN).
# 1 [unit] = [factor] LB
_UNIT_TO_LB: dict[str, float] = {
    "LB":   1.0,
    "KG":   2.20462,
    "MT":   2200.0,           # 1 tonelada métrica = 1000 KG × 2.20462 = 2204.62
                              # Zoho UI muestra 2200 — usar 2200 para match con UI
}

# Conversión inversa: 1 LB = [factor] [unit]
_LB_TO_UNIT: dict[str, float] = {
    "LB":   1.0,
    "KG":   1.0 / 2.20462,    # 1 LB = 0.4536 KG
    "MT":   1.0 / 2200.0,
}

# Cajas estándar SUMIN: cuántas libras viene cada caja según producto.
# Cliente que pide "3 cajas de E7018 1/8" generalmente refiere caja de 50 LB
# para electrodos comunes (6010/6013/7018/7024) y caja de 10 LB para
# variantes más pequeñas. Si el query menciona el peso explícito
# ("3 cajas de 10 lbs"), usar ese — esto es solo fallback.
_DEFAULT_BOX_WEIGHTS_LB: dict[str, float] = {
    # Electrodos comunes (acero al carbón): caja típica 50 LB
    "6010": 50.0,
    "6011": 50.0,
    "6013": 50.0,
    "7014": 50.0,
    "7018": 50.0,
    "7024": 50.0,
    # Electrodos inox / hardfacing / especiales: caja típica 10 LB
    "e308": 10.0,
    "e309": 10.0,
    "e316": 10.0,
    "e312": 10.0,
    "ni-55": 10.0,
    "ni55":  10.0,
    "ni-99": 10.0,
    "ni99":  10.0,
    "everwear": 10.0,
    "hardplus": 10.0,
    "hard plus": 10.0,
}

# Excepciones: productos donde la unidad CAJA es la unidad base real (NO
# convertir a LB). Por ahora: tiza (144 und/caja).
_BOX_IS_BASE_UNIT_KEYWORDS = (
    "tiza", "chalk",
)


def _detect_box_weight_lb(product_name: str) -> float | None:
    """v30.1: extraer peso de caja del nombre del producto, o adivinar desde
    el alloy. Retorna None si no detectó nada confiable.

    Ejemplos:
      'electrodo 7018 1/8 50 lbs'   → 50.0
      '3 cajas de 10 lbs de 6011'   → 10.0
      'electrodo 6011 1/8'          → 50.0 (default para 6011)
      'tiza para soldar'            → None  (caja es unidad base)
      'careta básica'               → None
    """
    if not product_name:
        return None
    pname = product_name.lower()

    # Excepción: si producto va en CAJA como unidad base, no convertir
    for kw in _BOX_IS_BASE_UNIT_KEYWORDS:
        if kw in pname:
            return None

    # 1) Peso explícito en el nombre ("50 lbs", "10 lbs", "33 lb")
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:lbs?|libras?)\b", pname, re.IGNORECASE)
    if m:
        try:
            w = float(m.group(1))
            if 1 <= w <= 100:    # sanity check
                return w
        except ValueError:
            pass

    # 2) Default por alloy detectado en el nombre
    for kw, w in _DEFAULT_BOX_WEIGHTS_LB.items():
        if kw in pname:
            return w

    return None


def _convert_units(
    quantity: float,
    requested_unit: str,
    catalog_unit: str,
    catalog_rate: float,
    product_name: str = "",
    catalog_name: str = "",
) -> tuple[float, float, str, str] | None:
    """v30.1: Convertir cantidad+rate entre unidad pedida y unidad del catálogo.

    Devuelve (qty_final, rate_final, unit_final, note) o None si imposible.

    Reglas:
      - Si requested_unit == catalog_unit → devolver tal cual
      - LB ↔ KG ↔ MT: cotizar EN la unidad pedida (Daniel: 'bot cotiza en
        la unidad que pide el cliente'). Rate se ajusta usando _UNIT_TO_LB.
      - CAJA → LB: cotizar EN LB con quantity = N × peso_caja
        (Daniel: 'no se pone unidades caja… se pone treinta libras')
        Excepción: tiza/chalk → mantener CAJA como unidad.

    Returns:
      (qty_final, rate_final, unit_final, note)
      Donde note describe la conversión aplicada para log/transparencia.
    """
    rq  = _normalize_unit(requested_unit)
    cu  = _normalize_unit(catalog_unit)

    # Misma unidad — no hay conversión
    if rq == cu:
        return (quantity, catalog_rate, cu, "")

    # CAJA → LB (caso más común para electrodos)
    if rq == "CAJA" and cu == "LB":
        box_lb = _detect_box_weight_lb(product_name)
        if box_lb is None:
            # Producto exception (tiza) o no detectamos: NO convertir
            return None
        new_qty  = quantity * box_lb
        new_rate = catalog_rate    # rate POR LB se mantiene
        note     = f"{int(quantity)} caja(s) de {int(box_lb)} lbs → {new_qty:g} LB"
        return (new_qty, new_rate, "LB", note)

    # v32.5: ROLLO → LB. El microalambre de 33 LBS vive en LB en Zoho; '8
    # rollos' = 8 × 33 LB al precio por libra. zoho_create_estimate lo vuelve
    # a mostrar en ROLLO (_rollify_line_items) con la conversión de Zoho.
    if rq == "ROLLO" and cu == "LB":
        m_w = (_NAME_LBS_RE.search(catalog_name or "")
               or _NAME_LBS_RE.search(product_name or ""))
        if not m_w:
            return None
        roll_lb = float(m_w.group(1))
        new_qty = quantity * roll_lb
        note = f"{quantity:g} rollo(s) de {roll_lb:g} lbs → {new_qty:g} LB"
        return (new_qty, catalog_rate, "LB", note)

    # LB → CAJA (raro pero posible)
    if rq == "LB" and cu == "CAJA":
        # No common case for SUMIN; reject
        return None

    # KG ↔ LB (Daniel: rate × 2.20462 cuando catálogo LB y cliente pide KG)
    if rq in _UNIT_TO_LB and cu in _UNIT_TO_LB:
        # Convertir el rate al rate POR la unidad pedida
        # rate_per_kg = rate_per_lb × (LB por KG) = rate_per_lb × 2.20462
        rate_per_lb = catalog_rate / _UNIT_TO_LB.get(cu, 1.0)
        new_rate    = rate_per_lb * _UNIT_TO_LB.get(rq, 1.0)
        note        = f"convertido {cu}→{rq} (factor {_UNIT_TO_LB[rq] / _UNIT_TO_LB[cu]:.5f})"
        return (quantity, round(new_rate, 4), rq, note)

    # Otras conversiones no soportadas
    return None


_QUERY_STOPWORDS = {
    "el", "la", "los", "las", "un", "una", "unos", "unas",
    "de", "del", "al", "a", "en", "con", "sin", "para", "por",
    "es", "son", "está", "esta", "están", "estan",
    "me", "le", "lo", "se", "te", "mi", "tu",
    "que", "qué", "cual", "cuál", "como", "cómo",
    "y", "o", "u", "pero", "si", "no",
    "cuanto", "cuánto", "cuesta", "vale", "tienen", "hay",
    "manejan", "venden", "stock", "disponible",
    "precio", "busco", "necesito", "quiero", "puedes", "porfa", "porfavor",
    "favor", "buen", "buenos", "buena", "buenas", "dia", "día", "dias", "días",
    "tarde", "noche", "noches",
    "hola", "ok", "gracias", "saludos",
}


# ─── HONDURAS-SPECIFIC PRODUCT SYNONYMS ────────────────────────────────────
# Customers in Honduras call certain products by "wrong" technical names.
# We map them to whatever Zoho actually catalogs them as. Bot must NEVER
# explain the difference to the customer (per Daniel's rule) — just resolve.
_PRODUCT_SYNONYMS: dict[str, list[str]] = {
    # Manómetro = lo que clientes dicen para REGULADOR (técnicamente un
    # manómetro es solo el reloj indicador, pero en HN "manómetro" → regulador).
    "manometro": ["regulador", "reg"],
    "manómetro": ["regulador", "reg"],
    "manometros": ["regulador", "reg"],
    "manómetros": ["regulador", "reg"],
    # Varilla de carbon → arcair (electrodo de carbón para gouging)
    "carbon": ["arcair"],
    "carbón": ["arcair"],
    # "Reg." abreviado en Zoho — si cliente dice "regulador" buscar también "reg"
    "regulador": ["reg"],
    "reguladores": ["reg"],
    # Vidrio (#N) → vidrio para careta de soldar. SIN sinónimo "boquilla" — los
    # vidrios y las boquillas TIG comparten numeración (#10, #12), pero son
    # productos completamente distintos. Daniel reportó esto v19→v20:
    # "vidrio #12" se confundió con "BOQUILLA DE CERAMICA GAS LENS PARA TIG #12".
    # Forzamos "vidrio" → texto que prioriza el match de careta.
    "vidrio":   ["careta", "claro", "oscuro"],
    "vidrios":  ["careta", "claros", "oscuros"],
    # v25.2: SUMIN cataloga el microalambre ER70S-6 de forma inconsistente —
    # algunos variants dicen "MICROALAMBRE", otros "MICROALAMBRE COBRIZADO" o
    # "MICROALAMBRE COBRIZ". Todo ER70S-6 viene cobrizado por construcción, así
    # que cuando el cliente pide "microalambre" expandimos para que el prefilter
    # ranke también los items con "cobrizado" / "cobriz".
    "microalambre": ["cobrizado", "cobriz"],
}


# ─── DIMENSION NORMALIZATION ───────────────────────────────────────────────
# Customers say "2.4 mm" but Zoho indexes as "3/32"". We translate before
# searching. Common SUMIN electrode/welding-wire fractions only.
#
# v29.6 (jun-2026): Daniel reportó que "precio del e71t-gs de 0.8 mm de 10
# libras?" devolvió "No encontrados". El catálogo SÍ tiene el ítem
# (MICROALAMBRE E71T-GS 0.030"(0.8mm) 10 LBS A.A. SKU HANK-6010056) pero
# "0.8 mm" no se normalizaba a "0.030" porque la tabla empezaba en 1.6mm
# (electrodos). Para MIG/microalambre los diámetros son decimal-inch (0.030,
# 0.035, 0.045), NO fracciones. Agregar la fila 0.6→0.024, 0.8→0.030,
# 0.9→0.035, 1.0→0.040, 1.2→0.045 hace que el prefilter Y el LLM matcher
# vean "0.030" cuando el cliente escribe "0.8 mm".
_MM_TO_FRACTION: dict[str, str] = {
    # MIG / microalambre — decimal-inch (no fracciones)
    "0.6":  "0.024",
    "0.8":  "0.030",
    "0.9":  "0.035",
    "1.0":  "0.040",
    "1.2":  "0.045",
    # Electrodo / varilla — fracciones imperiales
    "1.6":  "1/16",
    "2.0":  "5/64",
    "2.4":  "3/32",
    "2.5":  "3/32",   # close enough
    "3.0":  "1/8",    # close enough
    "3.2":  "1/8",
    "3.25": "1/8",
    "4.0":  "5/32",
    "4.8":  "3/16",
    "5.0":  "3/16",   # close enough
    "5.6":  "7/32",
    "6.0":  "1/4",    # close enough
    "6.4":  "1/4",
    "8.0":  "5/16",
    "10.0": "3/8",
}

# v29.6: diámetros MIG decimal-inch que aparecen "raw" en queries del cliente
# (sin "mm" porque ya están en pulgadas decimales). Sirve para clasificar
# microalambre vs electrodo basado SOLO en el texto del query.
_MIG_DECIMAL_INCH_SIZES = {"0.024", "0.030", "0.035", "0.040", "0.045"}

# v29.6: prefijos/alloys que identifican un producto como MICROALAMBRE/MIG
# (rollos, unit=ROLLO) en lugar de ELECTRODO revestido (lb suelta, unit=LB).
# Cuando aparecen en el product name, el unit backfill debe ir a ROLLO, no LB.
_MICROALAMBRE_ALLOY_HINTS = (
    "e71t-gs", "e71t", "e71tgs",          # flux-cored gasless
    "er70s-6", "er70s6", "er70s-3", "er70s-7",
    "er308l", "er308", "er309l", "er309", "er316l", "er316",
    "er4043", "er5356",                    # aluminio MIG
    "microalambre", "micro alambre",
    "alambre mig", "alambre flux", "alambre fluxcore",
    "fluxcore", "flux cored", "fcaw", "gmaw",
    "cobrizado", "cobriz",                 # ER70S-6 a menudo se llama así
    "chromium",                            # alambres especiales overlay
    "600 ht", "600ht",
)


def _looks_like_microalambre(product_name: str) -> bool:
    """v29.6: True si el product name evidentemente describe un MIG/microalambre
    en lugar de un electrodo revestido. Usado para corregir el unit backfill
    (microalambre → ROLLO, electrodo → LB) en extract_items_for_quote.

    Heurística:
      1. Alloy/keyword conocido de MIG (E71T-GS, ER70S-6, microalambre, etc.)
      2. Diámetro decimal-inch típico de MIG (0.030, 0.035, 0.045)
      3. Diámetro en mm < 1.6 (todo lo más fino que el 1/16" es microalambre)
    """
    if not product_name:
        return False
    pname = product_name.lower()
    for kw in _MICROALAMBRE_ALLOY_HINTS:
        if kw in pname:
            return True
    # Decimal-inch sizes raw ("0.030", "0.035", "0.045")
    for size in _MIG_DECIMAL_INCH_SIZES:
        if re.search(rf"\b{re.escape(size)}\b", pname):
            return True
    # mm < 1.6
    for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*mm\b", pname, re.IGNORECASE):
        try:
            if float(m.group(1)) < 1.6:
                return True
        except ValueError:
            pass
    return False

# Common typos: "1.8" usually means "1/8" on phone keyboards (people miss the "/").
# Map ambiguous "X.Y" → "X/Y" only for valid SUMIN fractions to avoid corrupting
# real decimal numbers like "2.4 mm".
_DOT_FRAC_NORMALIZE: dict[str, str] = {
    "1.8": "1/8",
    "1.16": "1/16",
    "3.32": "3/32",
    "3.16": "3/16",
    "5.32": "5/32",
    "5.64": "5/64",
    "5.16": "5/16",
    "7.32": "7/32",
    "1.4": "1/4",
    "3.8": "3/8",
}

# v30.8: fracciones HABLADAS (notas de voz). Whisper transcribe "un octavo",
# "tres treinta y dos", "de un 16" — hay que convertirlas a la fracción para
# que el prefilter/matcher las vean. Caso real 02-nov: "tungsteno de un
# octavo" no matcheó ningún 1/8. Orden importa: multi-palabra primero.
_SPOKEN_FRAC_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\btres\s+octavos?\b", re.IGNORECASE), "3/8"),
    (re.compile(r"\b(?:un|1)\s+octavo\b", re.IGNORECASE), "1/8"),
    (re.compile(r"\b(?:un|1)\s+cuarto\b", re.IGNORECASE), "1/4"),
    (re.compile(r"\bcinco\s+dieciseis(?:avos?)?\b", re.IGNORECASE), "5/16"),
    (re.compile(r"\btres\s+dieciseis(?:avos?)?\b", re.IGNORECASE), "3/16"),
    (re.compile(r"\b(?:un|1)\s+dieciseis(?:avo)?\b", re.IGNORECASE), "1/16"),
    (re.compile(r"\bde\s+un\s+16\b", re.IGNORECASE), "de 1/16"),
    (re.compile(r"\bcinco\s+treinta\s*y\s*dos(?:avos?)?\b", re.IGNORECASE), "5/32"),
    (re.compile(r"\btres\s+treinta\s*y\s*dos(?:avos?)?\b", re.IGNORECASE), "3/32"),
    (re.compile(r"\bsiete\s+treinta\s*y\s*dos(?:avos?)?\b", re.IGNORECASE), "7/32"),
    (re.compile(r"\bcinco\s+sesenta\s*y\s*cuatro(?:avos?)?\b", re.IGNORECASE), "5/64"),
    (re.compile(r"\b(?:cinco|5)\s+treintaidos\b", re.IGNORECASE), "5/32"),
    (re.compile(r"\b(?:tres|3)\s+treintaidos\b", re.IGNORECASE), "3/32"),
]


# When the customer says "manómetro" WITHOUT specifying a pressure range
# ("0-30", "0-200") or face size ("1-1/2", "2 pulgadas", "200 PSI"), it's
# colloquial Honduras for "regulador". Replace the word so the prefilter
# doesn't keep literal MANOMETRO items at the top of the candidate list.
_MANOMETRO_HAS_SPECS_RE = re.compile(
    r"(\d+\s*-\s*\d+)|(\d+/\d+)|(\d+\s*pulgadas?)|(\d+\s*psi)",
    re.IGNORECASE,
)


# v27: accent stripping helper used by both _normalize_query_for_search and
# _prefilter_catalog. Customers write "panorámica" but Zoho indexes
# "PANORAMICA" — lowercased substring search misses without this.
import unicodedata as _unicodedata_v27

def _strip_accents(text: str) -> str:
    if not text:
        return text
    nfd = _unicodedata_v27.normalize("NFD", text)
    return "".join(ch for ch in nfd if _unicodedata_v27.category(ch) != "Mn")


# v27: weight-token extractor for the prefilter's hard-constraint scoring.
_WEIGHT_RE_V27 = re.compile(r"\b(\d+)\s*(?:lbs?|libras?|kg|kilos?)\b", re.IGNORECASE)


def _extract_weights(text: str) -> set[str]:
    if not text:
        return set()
    return {m.group(1) for m in _WEIGHT_RE_V27.finditer(text)}


def _normalize_query_for_search(text: str) -> str:
    """Apply synonym expansion + mm→fraction + typo fixes before catalog search.

    Examples:
      'electrodo 7018 2.4 mm'      → 'electrodo 7018 3/32 (2.4 mm)'
      'me genera 50 lbs de 7018 1.8' → 'me genera 50 lbs de 7018 1/8'
      'manometro para acetileno'   → 'regulador para acetileno reg'  (REPLACE — no specs)
      'manometro 0-30 1-1/2'        → 'manometro 0-30 1-1/2 regulador reg'  (APPEND — has specs)
      'varilla de carbon de 8 mm'  → 'varilla de carbon arcair de 5/16 (8 mm)'
    """
    if not text:
        return text
    out = text

    # v27 Bug B fix: strip Spanish accents FIRST so "panorámica" matches
    # "PANORAMICA" in catalog. Customers on phone keyboards write accents,
    # but the Zoho catalog is mostly unaccented. Bring both sides to the
    # same form so the prefilter's substring search works.
    out = _strip_accents(out)

    # 0) v25: weight canonicalization. Customers/orders write the rollo weight
    #    in many shapes: "33LB", "33lbs", "33 libras", "X 33LB". The Zoho
    #    catalog has them as "33 LBS" (with space). Without normalization,
    #    "33lb" is NOT a substring of "33 lbs" and the prefilter can't
    #    discriminate the 33-lb variant from 11-lb variant — both score the
    #    same because the alloy/diameter tokens dominate. Canonicalize to
    #    " <N> lbs " so the substring match in _prefilter_catalog works.
    out = re.sub(r"(\d+)\s*(?:lbs?|libras?)\b", r"\1 lbs", out, flags=re.IGNORECASE)

    # 0.5) v30.8: fracciones habladas (notas de voz) → fracción escrita
    for pat, frac in _SPOKEN_FRAC_PATTERNS:
        out = pat.sub(frac, out)

    # 1) "X.Y mm" → "X/Y" (mm to fraction)
    def _mm_repl(m):
        mm = m.group(1)
        frac = _MM_TO_FRACTION.get(mm) or _MM_TO_FRACTION.get(mm + ".0")
        if frac:
            return f"{frac} ({mm} mm)"
        return m.group(0)
    out = re.sub(r"\b(\d+(?:\.\d+)?)\s*mm\b", _mm_repl, out, flags=re.IGNORECASE)

    # 2) "X.Y" without "mm" but in SUMIN fraction set → "X/Y"
    def _dot_repl(m):
        candidate = m.group(0)
        return _DOT_FRAC_NORMALIZE.get(candidate, candidate)
    out = re.sub(r"\b\d+\.\d+\b", _dot_repl, out)

    # 3) Manómetro → regulador (with spec heuristic — see _MANOMETRO_HAS_SPECS_RE)
    out_lower = out.lower()
    if "manometro" in out_lower or "manómetro" in out_lower:
        if not _MANOMETRO_HAS_SPECS_RE.search(out):
            # No specs → REPLACE the word entirely so prefilter prefers REG. items
            out = re.sub(r"\bman[oó]metros?\b", "regulador", out, flags=re.IGNORECASE)
            out_lower = out.lower()
        # else: keep "manometro" + append synonyms below

    # 4) Synonym expansion (append).
    # Word-boundary check so "reg" gets added even when "regulador" is in the
    # text — Zoho indexes some items abbreviated as "REG. VICTOR ESS32-...".
    additions = []
    for word, synonyms in _PRODUCT_SYNONYMS.items():
        if word in out_lower:
            for syn in synonyms:
                if not re.search(rf"\b{re.escape(syn)}\b", out_lower) and syn not in additions:
                    additions.append(syn)
    if additions:
        out = out + " " + " ".join(additions)

    return out


def _query_tokens(text: str) -> list[str]:
    """Extract significant tokens for catalog pre-filtering.

    Applies synonym expansion + dimension normalization first so customer
    queries like "manómetro 2.4 mm" get tokens that match Zoho's "regulador 3/32".
    """
    if not text:
        return []
    original = text
    text = _normalize_query_for_search(text)
    # Debug log so we can trace in production whether normalization actually
    # ran for queries like "7018 2.4 mm". If logs show original==normalized
    # for queries that should change, we know the issue is upstream.
    if original != text:
        try:
            log_action("Catalog", "query_normalized",
                       f"'{original[:80]}' → '{text[:80]}'")
        except Exception:
            pass
    s = re.sub(r"[¿?¡!.,;:()\"]", " ", text.lower())
    raw = s.split()
    out: list[str] = []
    for tok in raw:
        tok = tok.strip("-")
        if not tok:
            continue
        if tok in _QUERY_STOPWORDS:
            continue
        if len(tok) < 2:
            continue
        out.append(tok)
    return out


def _is_aa_brand(item: dict) -> bool:
    """True if a Zoho item is the SUMIN-preferred American Alloy variant.
    AA gets preference when there's a tie with W.A. (Welding America)."""
    name = (item.get("item_name") or "").upper()
    desc = (item.get("description") or "").upper()
    mfr  = (item.get("manufacturer") or "").upper()
    brand = (item.get("brand") or "").upper()
    if mfr == "AA" or "AMERICAN ALLOY" in brand or "AMERICAN ALLOY" in name:
        return True
    if " A.A." in name or name.endswith(" A.A.") or " AA " in f" {name} ":
        return True
    return False


def _is_wa_brand(item: dict) -> bool:
    """True if item is W.A. (Welding America) — deprioritized vs A.A."""
    name = (item.get("item_name") or "").upper()
    if " W.A." in name or name.endswith(" W.A.") or " WA " in f" {name} ":
        return True
    return False


def _prefilter_catalog(query: str, catalog: list, top_n: int = 200) -> list:
    """Score each item by query-token overlap. Falls back to first `top_n` if no matches.

    Searches across name, SKU, description, and purchase_description — the last
    two are critical because Daniel "esconde" part numbers like '9-8215' in
    purchase_description rather than the visible name. Without that, customers
    asking for those part numbers hit "no encontrado" even though the A.A.
    equivalent is in stock.

    Brand bias: items with A.A. (American Alloy) get +1 point on ties — SUMIN's
    preferred line. So when both "ELECTRODO 7018 A.A." and "ELECTRODO 7018 W.A."
    match equally, A.A. wins.
    """
    tokens = _query_tokens(query)
    if not tokens or not catalog:
        return catalog[:top_n]
    # v27 Bug A: extract weights from the raw query for hard-constraint scoring.
    # When a customer says "11 lbs", the 11-LBS variant must win even if a
    # 33-LBS variant has more matching keywords (e.g. 'COBRIZADO' from synonym
    # expansion that happens to be in the 33-lb name but not the 11-lb name).
    query_weights = _extract_weights(query)
    scored: list[tuple[int, int, float, dict]] = []
    for item in catalog:
        raw_name = item.get("item_name") or ""
        # v27 Bug B: strip accents on the catalog side too. We compare
        # accent-stripped lowercase substrings so customer 'panorámica'
        # matches Zoho 'PANORAMICA'.
        name      = _strip_accents(raw_name).lower()
        sku       = _strip_accents(item.get("sku") or "").lower()
        descr     = _strip_accents(item.get("description") or "").lower()
        pdescr    = _strip_accents(item.get("purchase_description") or "").lower()
        score = 0
        for t in tokens:
            if t in name:
                score += 2
            if t in sku:
                score += 1
            # Description fields catch part numbers SUMIN catalogs as
            # purchase_description (e.g. "9-8215" hidden in BOQUILLA PARA
            # PLASMA 9-8210 A.A.). Lower weight than name to avoid false
            # positives on filler words.
            if descr and t in descr:
                score += 1
            if pdescr and t in pdescr:
                score += 2  # boost — part-numbers are usually in purchase_description

        # v27 Bug A: weight bonus/penalty. If query has a weight token (N lbs,
        # N kg), give a strong +6 bonus when candidate matches AND a strong -4
        # penalty when candidate has a different weight. This is essentially a
        # "hard constraint" without breaking the existing scoring for queries
        # that don't mention weight at all.
        if query_weights:
            cand_weights = _extract_weights(raw_name)
            if cand_weights:
                if query_weights & cand_weights:
                    score += 6
                elif cand_weights - query_weights:
                    score -= 4

        if score > 0:
            brand_boost = 1 if _is_aa_brand(item) else 0
            stock = float(item.get("stock_on_hand") or 0)
            scored.append((score, brand_boost, stock, item))
    if not scored:
        return catalog[:top_n]
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [it for _, _, _, it in scored[:top_n]]


_ROLLISH_RE = re.compile(
    r"\brollos?\b|\bspools?\b|microalambre|micro alambre|alambre|tubular|"
    r"e71t|er70s|er308|er309|er316|er4043|er5356|flux", re.IGNORECASE)


# v32.2 — regla de Daniel (09-dic): en ELECTRODOS inoxidables "308" es el 308-16,
# NO el 308L-16 (igual 309 y 316). El L solo cuando se pide con L. En varilla de
# aporte y microalambre solo existe la versión L, así que ahí no se toca.
_INOX_Q_RE = re.compile(r"(?<![\d.])(308|309|316)(\s?L\b)?", re.IGNORECASE)
_INOX_NAME_RE = re.compile(r"\b(308|309|316)(L)?\b", re.IGNORECASE)
_INOX_NOT_ELECTRODE_RE = re.compile(
    r"\b(varillas?|aporte|microalambre|alambre|tig|mig|ER\s?-?\s?3\d\d|rollos?)\b",
    re.IGNORECASE)


def _is_stick_electrode_name(name: str) -> bool:
    n = (name or "").upper()
    return "ELECT" in n and not _INOX_NOT_ELECTRODE_RE.search(n)


def _enforce_inox_grade(client_query: str, picked: dict | None, catalog: list) -> dict | None:
    """Si el pedido dice 308/309/316 SIN L y el match es un electrodo con L (o
    al revés), cambia al hermano del mismo diámetro que sí coincide. Si ese
    hermano no existe en ese diámetro, deja el match como está."""
    if not picked or not client_query:
        return picked
    name = picked.get("item_name") or picked.get("name") or ""
    if not _is_stick_electrode_name(name) or _INOX_NOT_ELECTRODE_RE.search(client_query):
        return picked
    mq, mn = _INOX_Q_RE.search(client_query), _INOX_NAME_RE.search(name)
    if not mq or not mn or mq.group(1) != mn.group(1):
        return picked
    wants_l, has_l = bool(mq.group(2)), bool(mn.group(2))
    if wants_l == has_l:
        return picked
    frac = re.search(r"\d+\s*/\s*\d+", name)
    if not frac:
        return picked
    frac_key = re.sub(r"\s", "", frac.group(0))
    sibs = []
    for it in catalog or []:
        nm = it.get("item_name") or it.get("name") or ""
        m2 = _INOX_NAME_RE.search(nm)
        f2 = re.search(r"\d+\s*/\s*\d+", nm)
        if (m2 and f2 and _is_stick_electrode_name(nm)
                and m2.group(1) == mq.group(1) and bool(m2.group(2)) == wants_l
                and re.sub(r"\s", "", f2.group(0)) == frac_key
                and float(it.get("rate") or 0) > 0):
            sibs.append(it)
    if not sibs:
        return picked
    sibs.sort(key=lambda it: ("W.A." in (it.get("item_name") or "").upper(),
                              -float(it.get("stock_on_hand") or 0)))
    log_action("ZohoAPI", "inox_grade_swap",
               f"'{client_query[:40]}': {name[:35]} → {sibs[0].get('item_name', '')[:35]}")
    return sibs[0]


# v32.5: identidad del alambre MIG/tubular para que un swap de peso no cambie
# de producto. 'ER70S-6', 'er70s6', '70S' (dicho en audio), 'E71T-1C', '600 HT',
# 'ER308L', 'ER4043'... Se normaliza sin espacios ni guiones y sin el 'ER'.
_WIRE_ALLOY_RE = re.compile(
    r"\b(?:ER\s?-?)?(\d{2,4}\s?-?[ST](?:\s?-\s?\w{1,3}|\w{1,3})?)\b"  # 70S-6, 71T-1C, 70S
    r"|\bE\s?-?(\d{2}T\s?-?\w{1,4})\b"                     # E71T-GS
    r"|\bER\s?-?(\d{3,4}L?(?:SI)?)\b"                       # ER308L, ER4043
    r"|\b(\d{3})\s?-?HT\b"                                  # 600 HT
    r"|\b(W\s?-?AS)\b",                                     # W-AS
    re.IGNORECASE)
_WIRE_DIAM_RE = re.compile(r"(?<![\d/])0?\.(0[2-9]\d)\b")


def _wire_alloys(text: str) -> set[str]:
    out = set()
    for m in _WIRE_ALLOY_RE.finditer(text or ""):
        g = next((x for x in m.groups() if x), "")
        key = re.sub(r"[\s\-]", "", g).upper()
        if m.group(4):
            key += "HT"
        elif m.group(3):
            key = "ER" + key
        if key and not re.fullmatch(r"\d+", key):
            out.add(key)
    return out


def _alloys_compatible(want: set[str], have: set[str]) -> bool:
    """'70S' (incompleto) es compatible con '70S6'; '70S6' no con '600HT'."""
    if not have:
        return False
    return any(w == h or h.startswith(w) or w.startswith(h)
               for w in want for h in have)


def _wire_diameters(text: str) -> set[str]:
    return {m.group(1) for m in _WIRE_DIAM_RE.finditer(text or "")}


def _enforce_weight_match(client_query: str, picked: dict | None,
                          focused: list) -> dict | None:
    """v30.4 (caso EST-007072, nov-2026): guard DETERMINÍSTICO post-LLM.
    Cliente pidió rollo de 2 LBS y Haiku devolvió el de 10 LBS aunque el
    prompt ya le decía que no. Las instrucciones al LLM no bastan — esto
    se verifica en código:
      • query con peso + item con peso DISTINTO → swap al variant del peso
        correcto si existe en los candidatos, si no NINGUNO (mejor preguntar
        que sustituir en silencio).
      • query con peso + item SIN peso en el nombre → solo se corrige en
        contexto de rollo (microalambre/alloys MIG); un electrodo por libra
        ('50 lbs de 6011') no se toca porque ahí el peso es la CANTIDAD.
    """
    if not picked:
        return picked
    q_w = _extract_weights(client_query)
    # v32.5: aleación pedida ≠ aleación del match (pidió '70S' y quedó el
    # 600 HT) → al variant de la aleación correcta (mismo diámetro y peso si
    # se pidieron); si no existe, NINGUNO.
    _pname0 = picked.get("item_name", "") or ""
    _q_alloy = _wire_alloys(client_query)
    _p_alloy = _wire_alloys(_pname0)
    if (_q_alloy and _p_alloy and _ROLLISH_RE.search(_pname0)
            and not _alloys_compatible(_q_alloy, _p_alloy)):
        _q_diam = _wire_diameters(client_query)
        for cand in focused:
            c_name = cand.get("item_name", "") or ""
            if (_alloys_compatible(_q_alloy, _wire_alloys(c_name))
                    and (not _q_diam or (_q_diam & _wire_diameters(c_name)))
                    and (not q_w or (q_w & _extract_weights(c_name)))
                    and float(cand.get("rate") or 0) > 0):
                log_action("ZohoAPI", "alloy_swap",
                           f"'{_pname0[:40]}' → '{c_name[:40]}' (pidió {sorted(_q_alloy)})")
                return cand
        log_action("ZohoAPI", "alloy_mismatch_none",
                   f"query='{client_query[:50]}' picked='{_pname0[:40]}'")
        return None
    if not q_w:
        return picked
    p_w = _extract_weights(picked.get("item_name", "") or "")
    if p_w and (q_w & p_w):
        return picked
    if not p_w and not _ROLLISH_RE.search(client_query):
        return picked
    # v32.5 (caso Eva 15-dic): pidió '8 rollos ER70S-6 0.035 de 33 lbs' y el
    # swap entregó 'MICROALAMBRE 600 HT DE 0.045 33 LBS' — solo miraba el peso.
    # El variant de reemplazo tiene que ser el MISMO alambre (aleación) y el
    # MISMO diámetro; si no hay, NINGUNO (el flujo reintenta sin filtro de
    # unidad y encuentra el ER70S-6 de 33 LBS que vive en LB).
    picked_name = picked.get("item_name", "") or ""
    want_alloy = _wire_alloys(client_query) or _wire_alloys(picked_name)
    want_diam = _wire_diameters(client_query) or _wire_diameters(picked_name)
    for cand in focused:
        c_name = cand.get("item_name", "") or ""
        c_w = _extract_weights(c_name)
        if want_alloy and not _alloys_compatible(want_alloy, _wire_alloys(c_name)):
            continue
        if want_diam and not (want_diam & _wire_diameters(c_name)):
            continue
        if (c_w & q_w) and float(cand.get("rate") or 0) > 0:
            log_action("ZohoAPI", "weight_swap",
                       f"'{(picked.get('item_name') or '')[:40]}' → "
                       f"'{(cand.get('item_name') or '')[:40]}' (query pedía {sorted(q_w)} lbs)")
            return cand
    if p_w:
        log_action("ZohoAPI", "weight_mismatch_none",
                   f"query='{client_query[:50]}' picked='{(picked.get('item_name') or '')[:40]}'")
        return None
    return picked


def match_product_to_catalog(client_query: str, catalog: list,
                             requested_unit: str = "") -> dict | None:
    """Pick the best-matching Zoho item for a free-text product description.

    Pipeline:
      1) Optional unit narrowing (LB/UND/KG).
      2) Token-based pre-filter so the LLM never has to scan 940 SKUs.
      3) Haiku 4.5 picks the SKU from the focused list.
      4) Resolve SKU → item, with fallbacks.
    """
    if not catalog:
        return None

    req_unit = _normalize_unit(requested_unit)
    filtered = catalog
    if req_unit:
        narrowed = [it for it in catalog
                    if _normalize_unit(it.get("unit", "")) == req_unit
                    # v32.5: el rollo de 33 LBS de ER70S-6 vive en LB en Zoho
                    # (se cotiza por rollo con la conversión de unidad). Si el
                    # cliente pide ROLLOS, esos microalambres también cuentan.
                    or (req_unit == "ROLLO"
                        and _normalize_unit(it.get("unit", "")) == "LB"
                        and _ROLLIFY_NAME_RE.search(it.get("item_name", "") or "")
                        and _NAME_LBS_RE.search(it.get("item_name", "") or ""))]
        if narrowed:
            filtered = narrowed

    focused = _prefilter_catalog(client_query, filtered, top_n=200)

    try:
        log_action("ZohoAPI", "prefilter",
                   f"query='{client_query[:60]}' "
                   f"in:{len(filtered)} out:{len(focused)} "
                   f"top3={[it.get('item_name','')[:40] for it in focused[:3]]}")
    except Exception:
        pass

    catalog_lines = []
    for item in focused:
        name = item.get("item_name", "")
        sku  = item.get("sku", "")
        rate = item.get("rate", 0)
        unit = item.get("unit", "")
        # Include short hint of description / purchase_description so the LLM
        # matcher can resolve queries that match by hidden part-number (e.g.
        # "9-8215" in purchase_description for "BOQUILLA PARA PLASMA 9-8210 A.A.").
        descr_hint = (item.get("purchase_description") or item.get("description") or "")[:60]
        descr_part = f" | desc: {descr_hint}" if descr_hint else ""
        if name:
            catalog_lines.append(f"SKU:{sku} | {name} | unit:{unit} | L.{rate}{descr_part}")
    catalog_text = "\n".join(catalog_lines)

    unit_hint = ""
    if req_unit == "ROLLO":
        # v32.5: un rollo de microalambre puede estar catalogado en ROLLO o en
        # LB (con el peso del rollo en el nombre) — los dos valen; lo que
        # manda es aleación + diámetro + peso del rollo.
        unit_hint = (
            "\n\nIMPORTANTE: el cliente pidió ROLLOS. Valen los ítems con unit "
            "ROLLO y también los microalambres con unit LB que traen el peso "
            "del rollo en el nombre (ej. '... ROLLO 33 LBS'). Elegí por "
            "aleación (ER70S-6, E71T-1, 600 HT...) + diámetro + peso del rollo; "
            "NUNCA cambies de aleación para conseguir el peso."
        )
    elif req_unit:
        unit_hint = (
            f"\n\nIMPORTANTE: el cliente pidió la cantidad en {req_unit}. "
            f"Prefiere SIEMPRE un ítem cuya columna unit sea {req_unit}. "
            f"NO elijas un ítem con otra unidad (por ejemplo, nunca UND si el cliente pidió LB)."
        )

    try:
        response = claude.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=60,
            messages=[{"role": "user", "content":
                f"El cliente pregunta por: \"{client_query}\"\n\n"
                f"Catálogo de productos disponibles (una línea por SKU):\n{catalog_text}"
                f"{unit_hint}\n\n"
                f"¿Cuál es el SKU del producto que mejor coincide con lo que pide el cliente?\n"
                f"PREFERENCIA DE MARCA: si hay items con \"A.A.\" (American Alloy) "
                f"y otros con \"W.A.\" (Welding America) que coinciden por igual, "
                f"SIEMPRE elegí el A.A. — es la línea preferida de SUMIN. "
                f"Solo elegí W.A. si A.A. no existe para ese producto.\n"
                f"DISAMBIGUACIÓN POR CATEGORÍA (no confundas categorías aunque "
                f"compartan número):\n"
                f"  • Si la consulta dice 'vidrio' o 'vidrios' (con o sin #N): "
                f"es un VIDRIO PARA CARETA de soldar — NUNCA elijas una boquilla, "
                f"copa, regulador o difusor, aunque tengan el mismo #.\n"
                f"  • Si la consulta dice 'boquilla' o 'tip': es una boquilla; "
                f"NUNCA elijas un vidrio.\n"
                f"  • Si la consulta dice 'careta' sin más detalle: es una "
                f"careta para soldadura, NO un vidrio.\n"
                f"ELECTRODO 7018 — LÍNEA POR DEFECTO:\n"
                f"  Si la consulta es '7018' (con o sin diámetro 1/8, 3/32, "
                f"5/32) SIN especificar la línea (sin 'E-Strike', 'EW', 'PRO', "
                f"etc.), elegí siempre la versión 'ESPECIAL' o A.A. ESPECIAL.\n"
                f"  La línea E-Strike es de gama económica y NO es la default. "
                f"Solo elegí E-Strike si el cliente lo pide por nombre.\n"
                f"BOQUILLAS VICTOR — DEFAULT POR USO:\n"
                f"  Si la consulta es 'boquilla #N marca Victor' (con N entre 1 y 5) "
                f"SIN especificar uso (sin 'para corte', 'para soldar', 'para MIG', "
                f"'para plasma', 'TIG'), por defecto es BOQUILLA DE OXICORTE — "
                f"línea 1-101- para acetileno. Es la más común en HN.\n"
                f"  • 'boquilla para SOLDAR' → solo si el cliente lo dice EXPLÍCITAMENTE.\n"
                f"  • 'boquilla para MIG'    → numeración por diámetro de alambre "
                f"(0.030, 0.035, 0.045, 0.8mm, 0.9mm, 1.2mm). Si la consulta tiene "
                f"esos diámetros, es MIG.\n"
                f"  • 'boquilla para PLASMA' → traen número de parte alfanumérico "
                f"(9-8215, 9-8210, etc.). Si la consulta tiene ese formato, es plasma.\n"
                f"  • 'boquilla para TIG'    → cerámica gas lens / 53N87 / similar.\n"
                f"PESO DEL ROLLO/SPOOL (CRÍTICO — bug v24): si la consulta menciona "
                f"un peso específico del rollo (ej. '33 LB', '33LBS', '33 libras', "
                f"'11 lbs', '44 lbs') Y los candidatos del catálogo tienen pesos "
                f"distintos en el nombre (típicamente microalambre/MIG viene en "
                f"rollos de 11 LBS, 33 LBS, 44 LBS, etc.), elegí EXCLUSIVAMENTE "
                f"el variant cuyo nombre contiene ese mismo peso. NO elijas un "
                f"variant de 11 LBS si el cliente pidió 33 LBS — un rollo de 33 "
                f"libras NO es lo mismo que uno de 11 libras y el precio difiere "
                f"por 3x. Si ningún variant matchea el peso pedido, responde "
                f"NINGUNO (es mejor decir 'no encontré' que entregar el variant "
                f"incorrecto).\n"
                f"MICROALAMBRE / COBRIZADO — son SINÓNIMOS para ER70S-6 (v25.2):\n"
                f"  SUMIN cataloga el microalambre ER70S-6 de forma INCONSISTENTE\n"
                f"  entre variants — algunos dicen 'MICROALAMBRE ER70S-6', otros\n"
                f"  'MICROALAMBRE COBRIZADO ER70S-6' o 'MICROALAMBRE COBRIZ ER70S-6'.\n"
                f"  TODO el ER70S-6 (también el ER70S-3, ER70S-7) viene cobrizado\n"
                f"  (copper-coated) por construcción del alambre — es el mismo\n"
                f"  producto bajo nombres distintos. Cuando el cliente pide\n"
                f"  'microalambre ER70S-6' sin más, los siguientes variants son\n"
                f"  TODOS válidos y debés elegir entre ellos discriminando SOLO\n"
                f"  por diámetro + peso del rollo:\n"
                f"    • 'MICROALAMBRE ER70S-6 0.035\" 11 LBS'\n"
                f"    • 'MICROALAMBRE COBRIZADO ER70S-6 0.035\" ROLLO 33 LBS'\n"
                f"    • 'MICROALAMBRE COBRIZ 0.045\" ER70S-6 33 LBS'\n"
                f"  NO devuelvas NINGUNO solo porque el nombre del catálogo tiene\n"
                f"  'COBRIZADO' o 'COBRIZ' extra — si el alloy + diámetro + peso\n"
                f"  coinciden, ES el producto que pide el cliente.\n"
                f"MARCAS DE MICROALAMBRE — equivalencias SUMIN:\n"
                f"  SUMIN NO importa Lincoln, Hobart, ESAB ni Miller para alambre\n"
                f"  MIG. Vende el equivalente americano (A.A. American Alloy) o\n"
                f"  sin marca explícita. Cuando el cliente pide 'MARCA LINCOLN'\n"
                f"  o 'Hobart' o cualquier marca importada para microalambre,\n"
                f"  IGNORÁ la marca y matcheá por alloy (ER70S-6, ER70S-3, etc.)\n"
                f"  + diámetro + peso. El equivalente que vende SUMIN cumple la\n"
                f"  misma AWS specification.\n"
                f"Responde SOLO el SKU exacto del producto, sin explicaciones. "
                f"Si no hay match claro, responde NINGUNO."}]
        ).content[0].text.strip()
        if not response or response.upper() == "NINGUNO":
            return None
        sku_clean = response.strip()

        picked = None
        for pool in (focused, filtered, catalog):
            for item in pool:
                if item.get("sku", "").strip() == sku_clean:
                    picked = item
                    break
            if picked:
                break
        if picked is None:
            for pool in (focused, catalog):
                for item in pool:
                    sku = item.get("sku", "")
                    if sku and (sku_clean in sku or sku in sku_clean):
                        picked = item
                        break
                if picked:
                    break
        # v30.4: verificación determinística de peso de presentación
        picked = _enforce_weight_match(client_query, picked, focused)
        # v32.2: electrodo inoxidable sin L ≠ con L
        return _enforce_inox_grade(client_query, picked, catalog)
    except Exception as e:
        try:
            log_action("ZohoAPI", "match_error", str(e))
        except Exception:
            pass
        return None

_INQUIRY_WORDS = [
    "tienen", "hay", "disponible", "stock", "venden", "manejan",
    "precio", "cuánto", "cuanto", "cuesta", "vale", "busco", "necesito",
    "electrodo", "alambre", "careta", "guante", "chaqueta", "delantal",
    "6011", "6013", "6010", "7018", "7024", "mig", "tig", "oxicorte",
    "disco", "lija", "esmeril", "varilla", "aluminio", "inoxidable",
    "ni-99", "ni99", "ni-55", "ni55", "308", "309", "316",
    "antorcha", "regulador", "boquilla", "tobera", "difusor",
    "kit", "equipo", "victor", "safecut", "respirador",
    # Revestimientos duros y electrodos especiales
    "hard plus", "hardplus", "american hard", "american sugar",
    "chrome carb", "chromecarb", "everwear", "ever wear",
    "e-300", "e300", "e-700", "e700",
    "8018", "9018", "11018", "12018",
    "tungsteno",
]

# Patterns that indicate the customer is giving a detail (diameter, quantity)
# that only makes sense in context of a previous product mention.
_CONTEXTUAL_FOLLOWUP_PATTERNS = [
    r"^\s*\d+\s*/\s*\d+\s*$",                          # "1/8", "5/32", "3 / 32"
    r"^\s*\d+\s*(lbs?|libras?|libra|kg|kilos?)\s*$",   # "10 lbs", "5 libras"
    r"^\s*\d+\s*$",                                    # "10", "100" (a veces cantidad)
    r"^\s*(de\s+|el\s+|la\s+)?\d+\s*/\s*\d+\b.*",     # "de 5/32", "el 1/8 porfa"
]


def _looks_like_contextual_followup(text: str) -> bool:
    """Heuristic: short message that only makes sense in context of a prior
    product mention (e.g. customer replying '5/32' after bot asked diameter)."""
    t = (text or "").strip().lower()
    if len(t) > 40 or not t:
        return False
    for pat in _CONTEXTUAL_FOLLOWUP_PATTERNS:
        if re.match(pat, t):
            return True
    return False


def _last_product_hint_from_history(history: list) -> str:
    """Scan the last few messages (both client and bot) for product keywords.
    Returns a snippet around the product mention, or '' if none found."""
    if not history:
        return ""
    # Look at the last 6 messages, newest first
    recent = list(history[-6:])
    recent.reverse()
    for msg in recent:
        content = (msg.get("content") or "").lower()
        if not content:
            continue
        for kw in _INQUIRY_WORDS:
            if kw in content:
                # Return a bounded snippet (max 120 chars) for the matcher
                return content[:120]
    return ""


def zoho_inventory_context(text: str, history: list | None = None) -> str:
    """Build a [INVENTARIO ZOHO] snippet to inject into the system prompt.

    Priority:
      1. If `text` itself mentions a product/inquiry keyword → search Zoho for `text`.
      2. If `text` is a short contextual follow-up (e.g. just '5/32' or '10 lbs')
         AND the recent history mentions a product → combine history hint + text
         and search Zoho for that combined query. This fixes the case where the
         bot asked 'qué diámetro?' and the customer replied only '5/32', losing
         the product context.
      3. Otherwise → return '' (no Zoho context needed).
    """
    history = history or []
    text_lower = (text or "").lower()
    has_inquiry = any(w in text_lower for w in _INQUIRY_WORDS)

    query = ""
    if has_inquiry:
        query = text
    elif _looks_like_contextual_followup(text):
        hint = _last_product_hint_from_history(history)
        if hint:
            query = f"{hint} {text}".strip()
            log_action("ZohoAPI", "contextual_lookup",
                       f"followup='{text}' hint='{hint[:60]}'")

    if not query:
        return ""

    try:
        catalog = fetch_zoho_catalog()
        if not catalog:
            return ""
        matched = match_product_to_catalog(query, catalog)

        # v30.7 (bug 02-nov, tungstenos 1/8 y 3/32): el matcher elige UN solo
        # item y devuelve NINGUNO cuando la consulta abarca VARIOS productos
        # (dos diámetros, varias variantes) → el cerebro quedaba sin precios y
        # decía "no me aparece en el sistema". Ahora SIEMPRE inyectamos además
        # los top candidatos del prefiltro con precio, como tabla de datos,
        # para que el cerebro resuelva consultas multi-producto él mismo.
        candidates_tbl = ""
        try:
            focused = _prefilter_catalog(_normalize_query_for_search(query), catalog, top_n=10)
            rows = []
            for it in focused[:10]:
                nm = it.get("item_name", "")
                if not nm:
                    continue
                rt = float(it.get("rate") or 0)
                un = it.get("unit", "") or "UND"
                st = it.get("stock_on_hand", "")
                if rt > 0:
                    rows.append(f"  - {nm} | base L{rt:g}/{un} → con ISV L{round(rt * 1.15, 2):,.2f} | stock {st}")
                else:
                    rows.append(f"  - {nm} | SIN PRECIO CARGADO | stock {st}")
            if rows:
                candidates_tbl = (
                    "\nCANDIDATOS DEL CATÁLOGO (datos reales Zoho; si la consulta "
                    "abarca varios productos/diámetros, usá los que apliquen de esta "
                    "lista — los montos 'con ISV' son los que se dan al cliente, en "
                    "tu formato de palabras):\n" + "\n".join(rows))
        except Exception as e2:
            log_action("ZohoAPI", "candidates_ctx_error", str(e2))

        if matched:
            item_name = matched.get("item_name", "")
            sku       = matched.get("sku", "")
            rate      = matched.get("rate", 0.0)
            unit      = matched.get("unit", "")
            price_ctx = ""
            if rate and rate > 0:
                rate_with_isv = round(rate * 1.15, 2)
                price_ctx = (f" Precio base Zoho: L{rate}/{unit} + ISV 15% = *L{rate_with_isv}/{unit}*. "
                             f"Da este precio directamente al cliente (ya incluye ISV).")
            return (f"\n\n[INVENTARIO ZOHO — DATO REAL]: Producto encontrado: '{item_name}' "
                    f"(SKU: {sku}).{price_ctx} "
                    f"Confirma disponibilidad y da precio con ISV incluido."
                    f"{candidates_tbl}")
        elif candidates_tbl:
            return (f"\n\n[INVENTARIO ZOHO — DATO REAL]: La consulta parece abarcar varios "
                    f"productos o variantes; no hay un único match."
                    f"{candidates_tbl}\n"
                    f"Si lo que pide el cliente NO está en la lista, decí que lo confirmás "
                    f"(puede estar catalogado con otro nombre) — nunca inventes precios.")
        else:
            return (f"\n\n[INVENTARIO ZOHO — DATO REAL]: No se encontró un producto claro en el "
                    f"catálogo de Zoho para la consulta del cliente. IMPORTANTE: esto NO significa que "
                    f"no lo tengamos — puede estar catalogado diferente o con otro nombre. "
                    f"Usa tu conocimiento del catálogo (system prompt) para responder. "
                    f"Solo di que no lo manejamos si el system prompt tampoco lo menciona.")
    except Exception as e:
        log_action("ZohoAPI", "context_error", str(e))
        return ""

# ════════════════════════════════════════════════════════════════════════════════
# ─── SUMIN AGENTS ────────────────────────────────────────────────────────────
# ════════════════════════════════════════════════════════════════════════════════

def _build_city_context(meta: dict) -> str:
    """Build [CIUDAD_CLIENTE] or [CIUDAD_YA_PREGUNTADA_ANTES] context string."""
    if meta.get("ciudad"):
        return f"\n\n[CIUDAD_CLIENTE: {meta['ciudad']}]"
    if meta.get("city_asked"):
        return ("\n\n[CIUDAD_YA_PREGUNTADA_ANTES: Ya preguntaste la ciudad en un mensaje "
                "anterior. NO vuelvas a preguntar. Si necesitás ciudad para flete/envío, "
                "asume San Pedro Sula por defecto y continuá.]")
    return ""

def _update_city_from_text(meta: dict, text: str, history: list):
    """Detect city from new message or recent history; persist to meta."""
    detected = detect_city(text)
    if detected:
        meta["ciudad"] = detected
        return
    if not meta.get("ciudad"):
        for msg in (history[-6:] if len(history) >= 6 else history):
            c = detect_city(msg.get("content", ""))
            if c:
                meta["ciudad"] = c
                return

def sales_agent(from_number: str, from_name: str, text: str, state: dict):
    """SUMIN: Handle sales inquiries with real-time Zoho inventory check."""
    log_action("SalesAgent", "processing", f"{from_name}: {text}")
    if from_number not in state["conversations"]:
        state["conversations"][from_number] = []
    meta = get_conv_meta(state, from_number)
    if from_name and from_name != from_number:
        meta["name"] = from_name
    meta["last_active"] = datetime.now().isoformat()
    meta["last_msg"] = text[:80]
    history = state["conversations"][from_number]

    _update_city_from_text(meta, text, history)
    city_ctx = _build_city_context(meta)
    zoho_ctx = zoho_inventory_context(text, history=history)
    mig_ctx = _build_mig_attended_context(meta)
    # v30 Nivel 2: build el prompt slim según el contexto del turno
    base = _build_sumin_system(text, history)
    system = base + city_ctx + zoho_ctx + mig_ctx + _build_internal_assistant_context(from_number)
    response = claude_respond(system, history, text)

    # If Claude asked about city in this response, mark it as asked so we don't
    # ask again in future messages of this same conversation.
    if not meta.get("ciudad") and bot_asked_city(response):
        meta["city_asked"] = True
        log_action("SalesAgent", "city_asked_flag", from_number)

    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": response})
    state["conversations"][from_number] = history[-20:]
    wa_send(from_number, response)
    log_action("SalesAgent", "sent_response", response[:100])
    save_state(state)

def _build_internal_assistant_context(from_number: str) -> str:
    """v30.3: módulo de prompt para números trusted (Daniel y equipo SUMIN).
    El bot deja de tratarlos como clientes y actúa como asistente interno."""
    if not is_trusted_number(from_number):
        return ""
    return (
        "\n\n## MODO ASISTENTE INTERNO (número trusted de SUMIN)\n"
        "Estás hablando con Daniel o personal interno de SUMIN, NO con un cliente. "
        "Él suele estar atendiendo a un cliente en paralelo por otro canal y te usa "
        "de asistente rápido.\n"
        "- Respondé DIRECTO y corto: el dato primero (precio, stock, tarifa, equivalencia). "
        "Sin saludos de cliente, sin '¿en qué puedo ayudarle?', sin ofrecer 'proceder con el pedido'.\n"
        "- Puede pedir cotizaciones a nombre de terceros: 'a nombre de X', 'consumidor final', "
        "'para la empresa Y'. El nombre puede CAMBIAR entre cotizaciones — usá siempre el último "
        "que indique para esa cotización, sin cuestionarlo.\n"
        "- No apliques el flujo de preguntar ciudad ni el patrón saludo-aparte: es tráfico interno.\n"
    )


def _build_mig_attended_context(meta: dict) -> str:
    """If this conversation already had its MIG handoff resolved (Daniel
    replied with a system number), inject a context block so the LLM does
    NOT loop back into 'pedir foto del difusor' when the customer asks for
    boquilla/tobera/difusor for that system. v23 fix."""
    info = meta.get("mig_attended") or {}
    if not info:
        return ""
    try:
        if datetime.fromisoformat(info.get("until", "")) < datetime.now():
            return ""
    except Exception:
        return ""
    system_name = info.get("system_name", "")
    return (
        "\n\n═══ MIG HANDOFF YA ATENDIDO (CONTEXTO DE ESTA CONV) ═══\n"
        f"En mensajes anteriores ya identificamos que el consumible MIG del "
        f"cliente corresponde al sistema **{system_name}**. NO volver a pedir "
        f"foto del difusor — esa foto ya fue analizada por un asesor humano. "
        f"Si el cliente ahora pide 'boquilla', 'tobera', 'difusor' o 'set "
        f"completo' SIN otro contexto nuevo, DAR PRECIOS DIRECTOS para el "
        f"sistema {system_name} y proceder con la cotización (cantidad y modo "
        f"de retiro). Solo pedir foto del difusor si el cliente menciona OTRO "
        f"consumible distinto al ya identificado.\n"
    )


# Hints en la respuesta del modelo de visión que indican que el cliente mandó un
# consumible MIG (difusor, portacontacto, tobera, antorcha). En esos casos hay tantas
# variables de compatibilidad (Lincoln Magnum / Miller / Tweco / Euro / etc.) que
# es mejor que un asesor humano lo atienda directo, en lugar de que el bot dé un
# análisis técnico largo y termine pidiendo más fotos.
_MIG_CONSUMABLE_HINTS = (
    "difusor", "diffuser", "gas diffuser",
    "portacontacto", "porta contacto", "punta de contacto", "contact tip",
    "tobera mig", "boquilla mig", "consumible mig", "consumibles mig",
    "antorcha mig", "magnum 100", "magnum 200", "magnum 300",
    "tweco", "euro mig", "lincoln magnum", "miller mig",
)


def _looks_like_mig_consumable(product_info: str) -> bool:
    p = (product_info or "").lower()
    return any(k in p for k in _MIG_CONSUMABLE_HINTS)


# Hints en la respuesta del modelo de visión que indican electrodo de TUNGSTENO TIG.
# Se vende por unidad. Cualquier color/dopaje cuenta:
#   Torio 2% (rojo), Cerio 2% (gris), Lantano (azul, dorado), Puro (verde),
#   Rare Metals (morado).
_TUNGSTEN_HINTS = (
    "tungsteno", "tungsten", "tig",
    "torio", "cerio", "lantano", "rare metals", "puro verde",
    "wt-20", "wc-20", "wl-15", "wl-20", "wp",  # designaciones AWS
)

# Hints que indican electrodo común de revestido (se vende por libra):
# 6011, 6013, 7018, 7018-1, 7024, 309-16, 308-16, 316-16, 800/INCONEL, etc.
_LB_ELECTRODE_HINTS = (
    "electrodo 6011", "electrodo 6013", "electrodo 7018", "electrodo 7024",
    "electrodo 309", "electrodo 308", "electrodo 316",
    "e6011", "e6013", "e7018", "e7024", "e309", "e308", "e316",
    "inconel", "nicrfe", "electrodo 800", "e800",
    "electrodo revestido", "revestido", "stick electrode",
)


def _quantity_question_for_product(product_info: str) -> str:
    """Decide whether to ask the customer for quantity in LBS or UND.

    Tungsten TIG electrodes are sold by unit; common stick electrodes
    (6011/7018/309-16/etc.) are sold by pound. Anything else defaults to UND.
    """
    p = (product_info or "").lower()
    # Tungsten check is FIRST because tungsten lines may also contain "electrodo"
    if any(k in p for k in _TUNGSTEN_HINTS):
        return "¿Cuántas unidades necesita?"
    if any(k in p for k in _LB_ELECTRODE_HINTS):
        return "¿Cuántas libras necesita?"
    return "¿Cuántas unidades necesita?"


# ════════════════════════════════════════════════════════════════════════════════
# ─── POST-COTIZACIÓN: CONFIRMACIÓN / CORRECCIÓN ──────────────────────────────
# ════════════════════════════════════════════════════════════════════════════════
# Después de un direct-send (bypass para trusted users) el bot pregunta al
# usuario si los items están bien. Si el usuario corrige cantidades o productos,
# el bot actualiza el estimate en Zoho y manda PDF nuevo.

CONFIRMATION_TTL_MIN = 30   # minutos vigentes después de mandar PDF
# Confirm keywords are split by length: short ones need WORD BOUNDARIES (otherwise
# words like "tenSIle" or "tenemoS Ipads" trigger the "si" fast-path and the bot
# wrongly confirms a pending quote when the user is actually starting a new one).
_CONFIRM_KEYWORDS_LONG = (
    "todo bien", "todo correcto", "correcto",
    "confirmo", "confirmado", "está bien", "esta bien", "perfecto",
)
_CONFIRM_KEYWORDS_SHORT = ("ok", "okay", "sí", "si", "yes")  # require \b...\b
_CONFIRM_KEYWORDS_EMOJI = ("✅", "👍")
_CONFIRM_SHORT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in _CONFIRM_KEYWORDS_SHORT) + r")\b",
    re.IGNORECASE,
)


def _is_confirm_message(text: str) -> bool:
    """True if `text` is a confirmation reply (✅ / ok / sí / "todo bien" / etc.).
    Uses word boundaries for short keywords to avoid false positives on words
    that contain "si" or "ok" as substring (tenSIle, marOK, etc.)."""
    if not text:
        return False
    t = text.lower()
    if any(e in t for e in _CONFIRM_KEYWORDS_EMOJI):
        return True
    if any(k in t for k in _CONFIRM_KEYWORDS_LONG):
        return True
    if _CONFIRM_SHORT_RE.search(t):
        return True
    return False


# Backward-compat alias (used by parser fast-path; preserved so other code
# referring to CONFIRM_KEYWORDS as a flat tuple still works).
CONFIRM_KEYWORDS = _CONFIRM_KEYWORDS_LONG + _CONFIRM_KEYWORDS_SHORT + _CONFIRM_KEYWORDS_EMOJI


def _build_confirmation_message(line_items: list[dict], total: float, est_number: str) -> str:
    """Plain-text fallback (used inside the interactive list body, and as a backup
    if the interactive send fails)."""
    lines_txt = "\n".join(
        f"  {i+1}. {li['quantity']:g} {li.get('unit','UND')} · {li['name']} · "
        f"L{li['rate'] * li['quantity'] * 1.15:,.2f}"
        for i, li in enumerate(line_items)
    )
    return (
        f"📋 *Confirme los items — cotización #{est_number}*\n"
        f"{lines_txt}\n"
        f"                                ───────\n"
        f"                       *Total:* L{total:,.2f}"
    )


def _send_confirmation_prompt(to: str, line_items: list[dict], total: float, est_number: str) -> None:
    """Send the post-PDF confirmation prompt as a WhatsApp interactive list.

    User taps:
      • "✅ Todo correcto"            → confirms
      • "📝 Corregir item N"          → bot asks what to change for item N
      • "❌ Cancelar / dejar pendiente" → drops the confirmation state

    For multiple corrections in one go, the user can type/audio anything during
    the list-reply window and confirmation_agent's text path handles it.
    """
    body = _build_confirmation_message(line_items, total, est_number)
    rows = [{"id": "confirm_ok", "title": "✅ Todo correcto"}]
    for i, li in enumerate(line_items[:8]):  # WA limit: 10 rows total; reserve 2 for actions
        idx = i + 1
        title = f"📝 Corregir item {idx}"[:24]
        descr = f"{li['quantity']:g} {li.get('unit','UND')} · {li['name']}"[:72]
        rows.append({"id": f"correct_{idx}", "title": title, "description": descr})
    rows.append({"id": "cancel", "title": "❌ Cancelar"})
    sections = [{"title": "Acciones", "rows": rows}]
    try:
        wa_send_interactive_list(
            to=to,
            body_text=body,
            button_label="Revisar items",
            sections=sections,
            header_text=f"Cotización #{est_number}",
            footer_text="Tapeá una opción o respondé por texto/audio",
        )
    except Exception as e:
        log_action("ConfirmAgent", "interactive_send_error", str(e)[:200])
        # Fallback to plain text + "Respondé: ..." instructions
        wa_send(to, body + "\n\nRespondé:\n  • *✅* si está todo correcto\n  • Número 1-N para corregir")


def _save_pending_confirmation(meta: dict, *, estimate_id: str, estimate_number: str,
                                customer_id: str, customer_name: str,
                                line_items: list[dict], total: float) -> None:
    """Snapshot the just-sent quote in conv_meta so a subsequent message can
    correct it. Expires after CONFIRMATION_TTL_MIN minutes."""
    from datetime import timedelta
    meta["pending_confirmation"] = {
        "estimate_id":     estimate_id,
        "estimate_number": estimate_number,
        "customer_id":     customer_id,
        "customer_name":   customer_name,
        "line_items":      [dict(li) for li in line_items],
        "total":           total,
        "expires_at":      (datetime.now() + timedelta(minutes=CONFIRMATION_TTL_MIN)).isoformat(),
        "awaiting_field_for_item": None,  # set to N when user replied "N" alone
    }


def _confirmation_expired(pc: dict) -> bool:
    try:
        return datetime.fromisoformat(pc["expires_at"]) < datetime.now()
    except Exception:
        return True


def _parse_confirmation_response(text: str, items: list[dict]) -> dict:
    """Parse the user's reply into an action structure that supports multiple
    corrections in one message ("el 6011 eran 800 y el 800 eran 200" → 2 corrections).

    Returns one of:
      {"action": "confirm"}
      {"action": "cancel"}
      {"action": "ask_what_to_change", "item_index": N}
      {"action": "corrections", "corrections": [{"item_index": N, "field": "quantity"|"product", "new_value": ...}, ...]}
      {"action": "ambiguous"}

    `items` is the current list of line_items (used so the LLM can match products
    by name like "el 6011" → item index whose name contains "6011").
    """
    t = (text or "").strip().lower()
    items_count = len(items)
    # Fast path 1: explicit confirm keywords (word-boundary safe — see _is_confirm_message)
    if _is_confirm_message(t):
        if "no" not in t.split()[:3]:
            return {"action": "confirm"}
    # Fast path 2: bare digit "1" / "el 2" / "item 3"
    m = re.fullmatch(r"\s*(?:item\s+|el\s+)?(\d+)\s*", t)
    if m:
        idx = int(m.group(1))
        if 1 <= idx <= items_count:
            return {"action": "ask_what_to_change", "item_index": idx}
    # Fast path 3: "cancel" / "cancelar" / "dejar pendiente"
    if any(k in t for k in ("cancelar", "cancel", "dejar pendiente", "después", "luego")):
        return {"action": "cancel"}
    # LLM fallback — supports multi-correction in one message
    items_brief = "\n".join(
        f"  {i+1}. {li.get('quantity', '?'):g} {li.get('unit') or 'UND'} · {li.get('name', '')}"
        for i, li in enumerate(items)
    )
    prompt = (
        f"El usuario está respondiendo a una confirmación de cotización. Items actuales:\n"
        f"{items_brief}\n\n"
        f"Mensaje del usuario: \"{text}\"\n\n"
        f"Devolvé JSON puro (sin markdown). UNA de estas formas:\n"
        f'  {{"action":"confirm"}} — usuario aprueba (ok/sí/todo bien/perfecto/✅)\n'
        f'  {{"action":"cancel"}} — usuario quiere cancelar/dejar pendiente\n'
        f'  {{"action":"ask_what_to_change","item_index":N}} — menciona un número sin decir qué\n'
        f'  {{"action":"corrections","corrections":[{{...}},{{...}}]}} — '
        f"una o más correcciones, donde cada una es:\n"
        f'    {{"item_index":N, "field":"quantity"|"product", "new_value":<num o str>}}\n'
        f'  {{"action":"ambiguous"}} — no podés interpretar\n\n'
        f"Reglas:\n"
        f"- Si el usuario menciona un producto por nombre (\"el 6011\", \"el 309\"), buscalo en\n"
        f"  los items y devolvé el item_index correcto (1-{items_count}).\n"
        f"- Múltiples correcciones en un solo mensaje: devolvé TODAS en \"corrections\".\n"
        f"- Si el usuario corrige cantidad: field=\"quantity\", new_value es número.\n"
        f"- Si corrige producto/diámetro: field=\"product\", new_value es string.\n"
        f"- PESO DEL ROLLO vs CANTIDAD (crítico — bug v24):\n"
        f"  Un peso como '33 lbs' / '33 libras' / '11 LB' puede ser AMBIGUO.\n"
        f"  Regla: si el item actual tiene un peso en su nombre (ej.\n"
        f"  'MICROALAMBRE 11 LBS' o 'ROLLO 0.045 X 11 LBS') y el usuario\n"
        f"  menciona un peso DISTINTO ('33 lbs', 'de 33 libras', 'er70s-6 de\n"
        f"  33 lbs'), entonces es un CAMBIO DE VARIANT (otro rollo del mismo\n"
        f"  alambre pero en presentación distinta) — NO es la cantidad de\n"
        f"  rollos. field=\"product\", new_value es el mensaje completo del\n"
        f"  usuario para que el matcher elija el rollo correcto.\n"
        f"  Solo es cantidad si el usuario dice algo como 'cantidad 33',\n"
        f"  'son 33', '33 rollos', 'quiero 33', '33 unidades' (sin lbs/libras).\n\n"
        f"Ejemplos:\n"
        f'  "el 6011 eran 800 y el 800 eran 200" →\n'
        f'    {{"action":"corrections","corrections":[\n'
        f'       {{"item_index":<idx_6011>, "field":"quantity", "new_value":800}},\n'
        f'       {{"item_index":<idx_800>, "field":"quantity", "new_value":200}}\n'
        f"     ]}}\n"
        f'  "1: cantidad 800" → corrections con un solo item\n'
        f'  "el 1: er70s-6 de 33 lbs" (item actual es MICROALAMBRE 11 LBS) →\n'
        f'    {{"action":"corrections","corrections":[\n'
        f'       {{"item_index":1, "field":"product", "new_value":"er70s-6 de 33 lbs"}}\n'
        f"     ]}}\n"
        f'  "el 1: 33 rollos" → quantity=33 (no menciona lbs/libras)\n'
        f'  "todo bien" → confirm\n'
        f'  "cancela / dejar pendiente" → cancel'
    )
    try:
        msg = claude.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=400,
            system="Sos un parser estructurado de respuestas. Devolvés solo JSON puro.",
            messages=[{"role": "user", "content": prompt}],
        )
        raw = msg.content[0].text.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
        data = json.loads(raw)
        if isinstance(data, dict) and "action" in data:
            return data
    except Exception as e:
        log_action("ConfirmAgent", "parse_error", str(e)[:200])
    return {"action": "ambiguous"}


_SPEC_DIAM_RE = re.compile(
    r"(?<![\d/.])(?:\d{1,2}/\d{1,2}|0?\.\d{2,3}|\d(?:\.\d)?\s?mm)(?![\d/])", re.IGNORECASE)
_SPEC_WEIGHT_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:lbs?|libras?|kg|kilos?)\b", re.IGNORECASE)


def _carry_item_specs(new_text: str, old_name: str) -> str:
    """v32.4: al corregir el PRODUCTO de un item ('2 rollos de e71t-gs de 2
    libras'), si la corrección no trae diámetro o peso de presentación y el
    item que se corrige sí, se conservan los del item. Caso real 11-dic: el
    cambio de rollo de 10 a 2 libras devolvió el de 0.030" en vez del 0.035"."""
    if not new_text or not old_name:
        return new_text
    # solo si es el MISMO tipo de producto (comparten un código/palabra, o es
    # un cambio de electrodo por otro electrodo); si no, no se arrastra nada
    _generic = {"para", "con", "rollo", "rollos", "libra", "libras", "lbs", "und",
                "unidad", "unidades", "electrodo", "electrodos", "boquilla", "boquillas",
                "varilla", "varillas", "microalambre", "alambre", "antorcha", "marca"}
    _tok = lambda t: {w for w in re.findall(r"[a-z0-9]+", _strip_accents(t).lower())
                      if len(w) >= 3 and not w.isdigit() and w not in _generic}
    same_family = bool(_tok(new_text) & _tok(old_name)) or (
        "ELECTRODO" in old_name.upper() and re.search(r"\bE?\d{4}\b", new_text))
    if not same_family:
        return new_text
    out = new_text
    if not _SPEC_DIAM_RE.search(out):
        m = _SPEC_DIAM_RE.search(old_name)
        if m:
            out += f" {m.group(0)}"
    if not _SPEC_WEIGHT_RE.search(new_text):
        m = _SPEC_WEIGHT_RE.search(old_name)
        if m:
            out += f" {m.group(0)}"
    if out != new_text:
        log_action("ConfirmAgent", "specs_carried", f"'{new_text}' → '{out}'")
    return out


def _apply_one_correction(pc: dict, correction: dict) -> tuple[bool, str]:
    """Apply a single correction (item_index + field + new_value) to pc['line_items'].
    Returns (ok, error_msg). Mutates pc in place."""
    try:
        idx = int(correction.get("item_index", 0))
    except Exception:
        return False, "item_index inválido"
    field = correction.get("field", "")
    new_value = correction.get("new_value")
    if not (1 <= idx <= len(pc["line_items"])) or field not in {"quantity", "product"}:
        return False, f"item_index {idx} fuera de rango o field inválido"
    li = pc["line_items"][idx - 1]
    if field == "quantity":
        try:
            qty = float(str(new_value).replace(",", ""))
        except Exception:
            return False, f"cantidad inválida para item {idx}: {new_value!r}"
        li["quantity"] = qty
    else:
        # v20 fix: extract_items_for_quote only returns intent ({product, quantity,
        # unit}) — it does NOT search Zoho. Previously we copied ni["item_id"]/
        # ["name"]/["rate"], which were always missing → li kept the old values
        # and the "correction" was a silent no-op (Daniel reported this with
        # "vidrio #12 200 unidades" — bot said "Aplicando corrección" but the
        # PDF still had the old BOQUILLA TIG line).
        # Now go straight to the catalog matcher.
        new_value_str = _carry_item_specs(str(new_value).strip(), li.get("name") or "")
        # Use the existing unit if available — keeps the LB/UND/KG narrowing
        # consistent with what the customer originally asked for that line.
        prev_unit = li.get("unit") or ""
        matched = zoho_search_item_for_quote(new_value_str, requested_unit=prev_unit)
        # v32.5: igual que en la cotización — si con esa unidad no hay, buscar
        # sin filtro (el ER70S-6 de 33 LBS vive en LB aunque se pida en rollos).
        if (not matched or not matched.get("item_id")) and prev_unit:
            matched = zoho_search_item_for_quote(new_value_str, requested_unit="")
        if not matched or not matched.get("item_id"):
            return False, f"no encontré '{new_value_str}' en el catálogo"
        new_unit = matched.get("unit") or li.get("unit")
        new_rate = matched.get("rate") if matched.get("rate") is not None else li.get("rate")
        if (_normalize_unit(prev_unit) == "ROLLO"
                and _normalize_unit(new_unit) == "LB"):
            conv = _convert_units(quantity=float(li.get("quantity") or 1),
                                  requested_unit="ROLLO", catalog_unit="LB",
                                  catalog_rate=float(new_rate or 0),
                                  catalog_name=matched.get("name") or "")
            if conv is None:
                return False, (f"'{matched.get('name')}' se vende por libra y no "
                               f"sé el peso del rollo")
            li["quantity"], new_rate, new_unit, _ = conv
        li["item_id"] = matched.get("item_id") or li.get("item_id")
        li["name"]    = matched.get("name") or li.get("name")
        li["rate"]    = new_rate
        li["unit"]    = new_unit
        log_action("ConfirmAgent", "product_swap",
                   f"item={idx} '{new_value_str}' → {li['name']} (id={li['item_id']})")
    return True, ""


def _push_corrections_to_zoho_and_resend(
    from_number: str, pc: dict, meta: dict, state: dict,
) -> None:
    """Common tail for after one or more corrections were applied to pc['line_items']:
    push to Zoho, refresh expiry, resend PDF, resend confirmation prompt."""
    # v32.1: vendedor — el que ya traía la estimación (si se cargó por número)
    # o, si la creó el bot, el del número que la pidió.
    if "salesperson_id" in pc:
        _sp_id = pc.get("salesperson_id") or ""
    else:
        _sp_id = (_salesperson_for(from_number) or ("", ""))[0]
    upd = zoho_update_estimate(pc["estimate_id"], pc["customer_id"], pc["line_items"],
                               salesperson_id=_sp_id)
    if not upd:
        wa_send(from_number,
                f"No pude actualizar la cotización automáticamente. Por favor llame a "
                f"{ELECTRODE_REDIRECT_PHONE_HUMAN}.")
        meta.pop("pending_confirmation", None)
        save_state(state)
        return
    new_total = float(upd.get("total", 0))
    pc["total"] = new_total
    pc["awaiting_field_for_item"] = None
    from datetime import timedelta
    pc["expires_at"] = (datetime.now() + timedelta(minutes=CONFIRMATION_TTL_MIN)).isoformat()
    pdf_bytes = zoho_get_estimate_pdf(pc["estimate_id"])
    if pdf_bytes:
        wa_send_document(
            from_number, pdf_bytes,
            f"Cotizacion_SUMIN_{pc['estimate_number']}_corregida.pdf",
            f"Cotización #{pc['estimate_number']} (corregida) — SUMIN",
        )
    _send_confirmation_prompt(from_number, pc["line_items"], new_total, pc["estimate_number"])
    save_state(state)


def confirmation_agent(
    from_number: str, from_name: str, text: str, state: dict,
    *, list_reply_id: str | None = None, on_ambiguous=None,
) -> None:
    """Handle the user's reply to a post-PDF confirmation prompt.

    Two entry-points:
      1. List reply (user tapped a row in the interactive list) — `list_reply_id`
         is set, `text` contains the row title (we ignore it and use the id).
      2. Plain text or transcribed audio — `list_reply_id` is None, `text` has
         the user's message; the parser extracts confirm/cancel/correct(s).
    """
    meta = get_conv_meta(state, from_number)
    pc = meta.get("pending_confirmation")
    if not pc:
        return
    if _confirmation_expired(pc):
        meta.pop("pending_confirmation", None)
        save_state(state)
        return

    items_count = len(pc["line_items"])

    # ─── List-reply path: structured ID dispatch ──────────────────────────
    if list_reply_id:
        log_action("ConfirmAgent", f"list_reply={list_reply_id}", "")
        if list_reply_id == "confirm_ok":
            wa_send(from_number, "Perfecto, cotización confirmada ✅ Gracias!")
            meta.pop("pending_confirmation", None)
            save_state(state)
            return
        if list_reply_id == "cancel":
            wa_send(from_number, "Listo, cotización dejada en pendiente. Si querés retomar, escribime.")
            meta.pop("pending_confirmation", None)
            save_state(state)
            return
        m = re.fullmatch(r"correct_(\d+)", list_reply_id)
        if m:
            idx = int(m.group(1))
            if not 1 <= idx <= items_count:
                wa_send(from_number, f"Solo hay items del 1 al {items_count}.")
                return
            li = pc["line_items"][idx - 1]
            pc["awaiting_field_for_item"] = idx
            save_state(state)
            wa_send(
                from_number,
                f"*Item {idx}*: {li['quantity']:g} {li.get('unit','UND')} · {li['name']}\n\n"
                f"¿Qué corregís? Podés escribir o mandarme nota de voz. "
                f"Ej: \"cantidad 800\", \"producto 6013 1/8\".",
            )
            return
        # Unknown id — fall through to text path
        text = list_reply_id

    # ─── Text/audio path ──────────────────────────────────────────────────
    awaiting_idx = pc.get("awaiting_field_for_item")
    if awaiting_idx:
        synth = f"el {awaiting_idx}: {text}"
        action = _parse_confirmation_response(synth, pc["line_items"])
        # Force item_index for any single correction returned
        if action.get("action") == "corrections":
            for c in action.get("corrections", []):
                c["item_index"] = awaiting_idx
    else:
        action = _parse_confirmation_response(text, pc["line_items"])

    act = action.get("action", "ambiguous")
    log_action("ConfirmAgent", f"action={act}", text[:80])

    if act == "confirm":
        wa_send(from_number, "Perfecto, cotización confirmada ✅ Gracias!")
        meta.pop("pending_confirmation", None)
        save_state(state)
        return

    if act == "cancel":
        wa_send(from_number, "Listo, cotización dejada en pendiente. Si querés retomar, escribime.")
        meta.pop("pending_confirmation", None)
        save_state(state)
        return

    if act == "ask_what_to_change":
        idx = int(action["item_index"])
        if not 1 <= idx <= items_count:
            wa_send(from_number, f"Solo hay items del 1 al {items_count}. ¿Cuál querés corregir?")
            return
        li = pc["line_items"][idx - 1]
        pc["awaiting_field_for_item"] = idx
        save_state(state)
        wa_send(
            from_number,
            f"*Item {idx}*: {li['quantity']:g} {li.get('unit','UND')} · {li['name']}\n\n"
            f"¿Qué corregís? Podés escribir o mandar nota de voz. "
            f"Ej: \"cantidad 800\", \"producto 6013 1/8\".",
        )
        return

    if act == "corrections":
        corrections = action.get("corrections") or []
        if not corrections:
            wa_send(from_number, "No detecté correcciones en tu mensaje. ¿Podés indicarme qué item y qué cambio?")
            return
        applied = 0
        errors  = []
        for c in corrections:
            ok, err = _apply_one_correction(pc, c)
            if ok:
                applied += 1
            else:
                errors.append(err)
        if applied == 0:
            wa_send(
                from_number,
                "No pude aplicar las correcciones: " + "; ".join(errors[:3]) +
                f". Llame al {ELECTRODE_REDIRECT_PHONE_HUMAN} si esto sigue fallando.",
            )
            return
        msg = f"Aplicando {applied} correcci" + ("ones" if applied > 1 else "ón") + " y regenerando PDF..."
        if errors:
            msg += f"\n(Algunas no se pudieron aplicar: {'; '.join(errors[:2])})"
        wa_send(from_number, msg)
        _push_corrections_to_zoho_and_resend(from_number, pc, meta, state)
        return

    # Ambiguous
    # v32.0: en los números internos, lo que no es confirmación ni corrección
    # (otra consulta, un precio, etc.) lo contesta el agente en vez de "No entendí".
    if on_ambiguous is not None and not list_reply_id and not awaiting_idx:
        log_action("ConfirmAgent", "ambiguous_to_agent", text[:80])
        on_ambiguous()
        return
    wa_send(
        from_number,
        "No entendí. Respondé con *✅* si todo está bien, o con un número (1-"
        f"{len(pc['line_items'])}) seguido del cambio (ej: \"1: cantidad 800\").",
    )


def vision_agent(from_number: str, from_name: str, media_id: str, mime_type: str, state: dict):
    log_action("VisionAgent", "processing_image", f"{from_name} sent image")
    image_bytes = wa_download_image(media_id)
    if not image_bytes:
        return
    if is_comprobante(image_bytes, mime_type):
        payment_agent(from_number, from_name, media_id, image_bytes, state)
        return

    product_info = identify_product(image_bytes, mime_type)

    # Consumible MIG → handoff a asesor humano:
    #   1. cliente recibe acuse breve (no engage técnico),
    #   2. Daniel (+50497041381) recibe la foto + ficha de la conversación
    #      para que tome la decisión de cuál sistema cotizar y le responda
    #      al cliente directo desde su WhatsApp (o desde el console).
    # Foto que es una LISTA / SOLICITUD DE COMPRA con varios items + cantidades →
    # extraer items estructurados y enrutar a quote_agent (mismo flujo que si el
    # cliente hubiera escrito "cotice 800 lbs de 6011, 800 lbs de 7018, ...").
    # Para usuarios trusted (Eduardo, Daniel, tablets) el bypass del v8 lleva a
    # estimate + PDF directo. Para clientes externos cae en /approvals.
    order = try_extract_order_from_image(image_bytes, mime_type)
    if order:
        items = order["items"]
        excluded = order.get("excluded", [])

        def _qty_num(it: dict) -> float:
            """Coerce quantity to float — the LLM occasionally returns strings."""
            try:
                return float(it.get("quantity", 1) or 1)
            except (TypeError, ValueError):
                return 1.0

        items_text = "\n".join(
            f"  • {_qty_num(it):g} {it.get('unit') or ''} {it['product']}".replace("  ", " ").rstrip()
            for it in items
        )
        ack = f"Recibimos su lista 📋 Encontramos:\n{items_text}"
        if excluded:
            excluded_text = "\n".join(
                f"  • {e.get('product','?')} ({e.get('reason') or 'excluido'})"
                for e in excluded
            )
            ack += f"\n\nExcluidos (no se cotizan):\n{excluded_text}"
        ack += "\n\nGenerando cotización..."
        wa_send(from_number, ack)
        # Construir texto sintético que quote_agent puede parsear con su lógica
        # actual (cotice X de Y, Z de W, ...).
        synth_parts, no_diam = [], []
        for it in items:
            qty = _qty_num(it)
            unit = it.get("unit") or "und"   # v31.7: sin unidad → und, para el candado de cantidades
            prod = it["product"]
            # v31.7: '[sin diametro]' = la lista no trae fracción → preguntar
            if "[sin diametro]" in _strip_accents(prod.lower()):
                prod = re.sub(r"\s*\[sin diametro\]\s*", " ",
                              _strip_accents(prod), flags=re.IGNORECASE).strip()
                no_diam.append(prod)
            synth_parts.append(f"{qty:g} {unit} de {prod}")
        synthetic_text = "cotice " + ", ".join(synth_parts)
        # v31.7: cliente leído del membrete/correo → entra como 'a nombre de'
        customer = (order.get("customer_name") or "").strip()
        if customer:
            synthetic_text += f" a nombre de {customer}"
        log_action(
            "VisionAgent",
            "order_extracted",
            f"items={len(items)} excluded={len(excluded)} cust='{customer[:30]}' "
            f"no_diam={len(no_diam)} from={from_number}",
        )
        if AGENT_QUOTES_ENABLED and from_number in INTERNAL_AGENT_NUMBERS:
            # v32.0: la lista leída de la foto la cotiza el agente.
            _txt = "[Pedido leído de una foto que mandó Daniel] " + synthetic_text
            if no_diam:
                _txt += (" — OJO: la lista NO trae diámetro para: "
                         + "; ".join(no_diam[:5])
                         + ". Preguntá el diámetro antes de cotizar esos.")
            if excluded:
                _txt += " (los excluidos ya se le avisaron)"
            internal_agent_respond(from_number, from_name, _txt, state)
            return
        if no_diam:
            meta_v = get_conv_meta(state, from_number)
            meta_v["pending_unit_q"] = {"request_text": synthetic_text,
                                        "asked_at": datetime.now().isoformat()}
            save_state(state)
            wa_send(from_number,
                    "La lista no trae diámetro para:\n"
                    + "\n".join(f"• {p[:60]}" for p in no_diam[:5])
                    + "\n\n¿De qué diámetro los necesita? (ej. 1/8, 3/32, 1/16)")
            return
        quote_agent(from_number, from_name, synthetic_text, state)
        return

    if _looks_like_mig_consumable(product_info):
        log_action("VisionAgent", "mig_consumable_handoff", from_number)
        wa_send(
            from_number,
            "Recibimos su foto 👍 En breve uno de nuestros asesores le confirma la "
            "referencia exacta de ese consumible MIG.",
        )
        # Reenvío a Daniel para resolución manual.
        try:
            wa_forward_image(media_id, DANIEL_PHONE)
            handoff_note = (
                "📷 *Foto de consumible MIG recibida*\n"
                f"Cliente: {from_name or '(sin nombre)'} ({from_number})\n"
                f"Identificación AI: {product_info[:300]}\n\n"
                "Sistemas en stock (referencia interna):\n"
                "1️⃣ Miller serie 169 (4 piezas)\n"
                "2️⃣ M25 / Magnum 200 (3 piezas)\n"
                "3️⃣ M250 / Magnum 250 (3 piezas)\n"
                "4️⃣ MDX Miller nuevo (3 piezas)\n"
                "5️⃣ Tipo Binzel (3 piezas)\n"
                "6️⃣ Serie HD (3 piezas)\n\n"
                "✏️ Respondé un número (1-6) y opcionalmente notas, ej:\n"
                "  *1*  → bot le dice al cliente que su sistema es Miller 169\n"
                "  *2 le aclaramos que tenemos boquilla y difusor en stock*\n"
                "Si querés contestarle vos directo, escribile sin número."
            )
            wa_send(DANIEL_PHONE, handoff_note)
            # v10b: register a pending handoff so the next number-prefixed
            # reply from Daniel gets routed back to this customer. Stored
            # under Daniel's own conv meta so it's namespace-clean.
            from datetime import timedelta
            d_meta = get_conv_meta(state, DANIEL_PHONE)
            d_meta.setdefault("mig_handoffs", []).append({
                "customer_phone": from_number,
                "customer_name": from_name or "",
                "product_info": product_info[:500],
                "expires_at": (datetime.now() + timedelta(minutes=MIG_HANDOFF_TTL_MIN)).isoformat(),
            })
            save_state(state)
            log_action("VisionAgent", "mig_handoff_forwarded_to_daniel", from_number)
        except Exception as e:
            log_action("VisionAgent", "mig_handoff_forward_error", str(e)[:200])
        return

    # Para electrodos comunes (6011/7018/309-16/etc.) preguntamos en LIBRAS — se venden
    # por peso. Solo el electrodo de TUNGSTENO TIG se vende por unidad. El resto
    # (caretas, discos, alambre, etc.) sigue en unidades como default.
    qty_question = _quantity_question_for_product(product_info)
    response = f"Identificamos el producto:\n\n{product_info}\n\n{qty_question}"
    wa_send(from_number, response)

def payment_agent(from_number: str, from_name: str, media_id: str, image_bytes: bytes, state: dict):
    log_action("PaymentAgent", "processing", f"Comprobante from {from_name}")
    client_name = from_name.split()[0] if from_name else "estimado cliente"
    wa_send(from_number, f"Con gusto {client_name}! Recibimos su comprobante, ya lo procesamos ✅")
    CONFIRMACION_GROUP = os.environ.get("WA_CONFIRMACION_GROUP", "")
    OFICINA_SPS_NUMBER = os.environ.get("WA_OFICINA_SPS", "")
    if CONFIRMACION_GROUP:
        wa_forward_image(media_id, CONFIRMACION_GROUP)
    order = next((o for o in state.get("orders", [])
                  if o.get("client") == from_number and o.get("status") in ["quote_sent", "pending"]), None)
    if OFICINA_SPS_NUMBER:
        wa_forward_image(media_id, OFICINA_SPS_NUMBER)
        info = (f"📋 Pago recibido de {from_name} ({from_number})\n"
                f"Cotización: {order.get('quote','N/A') if order else 'N/A'}\n"
                "Favor procesar y enviar factura + guía de envío.")
        wa_send(OFICINA_SPS_NUMBER, info)
    if order:
        order["status"] = "payment_received"
        order["payment_date"] = datetime.now().isoformat()
    else:
        state["orders"].append({"client": from_number, "name": from_name,
                                "status": "payment_received", "payment_date": datetime.now().isoformat()})
    save_state(state)

def fulfillment_agent(message_data: dict, state: dict) -> bool:
    OFICINA_SPS_NUMBER = os.environ.get("WA_OFICINA_SPS", "")
    if message_data.get("from", "") != OFICINA_SPS_NUMBER:
        return False
    log_action("FulfillmentAgent", "checking_message", "Message from Oficina SPS")
    msg_type = message_data.get("type", "")
    text = message_data.get("text", {}).get("body", "") if msg_type == "text" else ""
    keywords = ["factura", "guía", "guia", "envío", "envio", "tracking", "número de guía"]
    if not (any(k in text.lower() for k in keywords) or msg_type == "document"):
        return False
    pending = sorted([o for o in state.get("orders", []) if o.get("status") == "payment_received"],
                     key=lambda x: x.get("payment_date", ""))
    if not pending:
        return True
    order = pending[0]
    client = order.get("client")
    if msg_type == "document":
        mid = message_data.get("document", {}).get("id")
        if mid: wa_forward_image(mid, client)
    elif msg_type == "image":
        mid = message_data.get("image", {}).get("id")
        if mid: wa_forward_image(mid, client)
    if text:
        wa_send(client, f"📦 Su pedido está en camino!\n{text}")
    order["status"] = "shipped"
    order["shipped_date"] = datetime.now().isoformat()
    save_state(state)
    return True

# ════════════════════════════════════════════════════════════════════════════════
# ─── ZOHO ESTIMATES / COTIZACIONES ───────────────────────────────────────────
# ════════════════════════════════════════════════════════════════════════════════

QUOTE_TRIGGERS = [
    "cotización", "cotizacion", "cotiza",   # "cotiza" cubre "cotiza el 6011", "cotizame", etc.
    "cotizar", "presupuesto",
    "estimación", "estimacion", "precio formal", "factura proforma",
    "me pueden cotizar", "me das una coti", "necesito una coti",
    "quiero una coti", "me hacen una coti", "pueden cotizar",
    "hágame cotización", "hagame cotizacion", "hágame una cotización",
    # Variantes informales muy comunes en Honduras (cotice/cotíceme/cotizeme):
    "cotice", "cotíce", "cotíceme", "coticeme", "cotizeme", "cotízeme",
    "me cotice", "me cotíce",
    # Forma corta "una coti" / "la coti":
    "una coti", "la coti",
    # v28.3 — Daniel reportó que el bot a veces solo manda texto cuando debería
    # mandar PDF. Estos triggers cubren "intent de compra" más amplio para
    # que se dispare el quote_agent (genera PDF automáticamente):
    "lo llevo", "me lo llevo", "lo quiero", "me lo paso a recoger",
    "lo paso a recoger", "vendido", "perfecto me sirve",
    "okay lo confirmo", "ok lo confirmo", "confirmo el pedido",
    "envíeme la cuenta", "envieme la cuenta", "envíame la cuenta",
    "envíame el detalle", "pásame el detalle",
    "me lo factura", "me lo facturan", "factura por favor",
    "factúrame", "facturame",
    "armame la cotización", "armame la coti",
    "pdf", "envíame pdf", "mandame pdf", "envíeme pdf",
    "documento", "comprobante de cotización",
]

# Regex para detectar patrones cantidad + unidad + producto típicos de SUMIN.
# Ej: "100 lbs de 6011", "5 cajas de 7018", "20 und de discos", "2 rollos de mig"
_QTY_PRODUCT_RE = re.compile(
    r"\b(\d{1,5})\s*(lb|lbs|libra|libras|kg|kilo|kilos|caja|cajas|"
    r"rollo|rollos|unidad|unidades|und|pza|pzas|piezas|metro|metros|"
    r"galon|galón|galones|disco|discos|par|pares)\b",
    re.IGNORECASE,
)


def detect_quote_request(text: str) -> bool:
    """Decide si el mensaje del cliente debe enrutarse al agente de cotización.

    Activa cotización si:
      (a) usa una palabra-gatillo explícita (cotíceme, cotización, etc.), o
      (b) menciona una cantidad + unidad ("100 lbs de 6011", "5 cajas de 7018"),
          ya que en Honduras los clientes piden cotización así sin la palabra.
    """
    t = text.lower()
    if any(kw in t for kw in QUOTE_TRIGGERS):
        return True
    # Patrón cantidad+unidad: implica intención de comprar/cotizar varios productos
    if _QTY_PRODUCT_RE.search(t):
        return True
    return False


# v29.2 — patrones de "el bot está esperando una respuesta a una pregunta de
# seguimiento". Si el último mensaje del bot pregunta "¿Cuántas unidades?" /
# "¿Desde qué parte?" / "¿Qué diámetro?", la respuesta corta del cliente NO
# debe disparar una nueva cotización.
_BOT_FOLLOWUP_QUESTION_PATTERNS = (
    # Cantidad
    "cuántas unidades", "cuantas unidades", "cuántas necesita", "cuantas necesita",
    "cuántos rollos", "cuantos rollos", "cuántas cajas", "cuantas cajas",
    "cuántas libras", "cuantas libras", "cuántos kilos", "cuantos kilos",
    "cuánto necesita", "cuanto necesita", "cuántos quiere", "cuantos quiere",
    "cantidad necesita", "qué cantidad",
    # Logística / ciudad
    "desde qué parte", "desde que parte", "qué parte del país", "que parte del pais",
    "está en san pedro", "esta en san pedro", "pasa por nuestra tienda",
    "san pedro o tegucigalpa", "donde nos escribe", "dónde nos escribe",
    # Specs
    "qué diámetro", "que diametro", "qué calibre", "que calibre",
    "qué presentación", "que presentacion", "con gas o sin gas",
    # v31.6: formas que usa el agente interno (caso real 04-nov: '¿Cuál
    # presentación necesitás?' → 'de 33 libras' cayó al flow de cotización
    # y matcheó el 600 HT equivocado)
    "cuál presentación", "cual presentacion", "cuáles versiones",
    "cuales versiones", "cuál de los", "cual de los", "cuál de las",
    "cual de las", "cuál necesitás", "cual necesitas", "cuál opción",
    "cual opcion", "cuál querés", "cual queres",
    "qué tipo", "que tipo", "qué marca", "que marca", "qué color", "que color",
    "qué grosor", "que grosor", "qué medida", "que medida",
    "qué número", "que numero", "qué modelo", "que modelo",
    "para qué uso", "para que uso",
    # Confirmación de identidad / billing
    "a nombre de quién", "a nombre de quien", "para qué empresa", "para que empresa",
    "me brinda el rtn", "me confirma el rtn",
)


def _is_followup_to_bot_question(text: str, history: list,
                                 internal: bool = False) -> bool:
    """v29.2 — True si el último turno del bot fue una pregunta de seguimiento
    y el mensaje actual del cliente es una respuesta corta a esa pregunta.

    Bug real (jun-2026, Erik Bonilla): bot pidió "¿Cuántas unidades necesita?",
    cliente respondió "6 unidades", bot detectó cantidad+unidad → trigger nueva
    cotización → pidió productos otra vez. Pérdida total del contexto.

    Returns True si:
      - el último mensaje del bot contiene una pregunta de seguimiento
      - el texto del cliente es SHORT (≤6 palabras) — respuesta breve
    """
    if not text or not history:
        return False
    # Mensajes cortos solamente (>6 palabras probablemente es nueva consulta)
    if len(text.split()) > 6:
        return False
    # Buscar último mensaje del bot
    last_bot_msg = None
    for m in reversed(history):
        if m.get("role") == "assistant":
            last_bot_msg = (m.get("content") or "").lower()
            break
    if not last_bot_msg:
        return False
    # ¿La pregunta del bot termina en "?" o tiene patrón de pregunta de seguimiento?
    if any(p in last_bot_msg for p in _BOT_FOLLOWUP_QUESTION_PATTERNS):
        return True
    # v31.6: para números INTERNOS (agente), el agente formula preguntas
    # libres que ninguna lista va a cubrir — cualquier pregunta del bot +
    # respuesta corta sin trigger de cotización cuenta como seguimiento.
    if internal and "¿" in last_bot_msg and not _explicit_new_quote_request(text):
        return True
    return False


def _explicit_new_quote_request(text: str) -> bool:
    """Stricter than `detect_quote_request` — TRUE only for explicit trigger
    phrases ("cotice", "cotización", "presupuesto", etc.), NOT for quantity+unit
    patterns alone. Used during a `pending_confirmation` window to decide
    whether the user is abandoning the prior cotización to start a new one,
    versus just correcting an item with a phrase like "el 6011 eran 800 lbs".
    """
    return any(kw in (text or "").lower() for kw in QUOTE_TRIGGERS)


def extract_items_for_quote(text: str, history: list) -> tuple[list[dict], str]:
    """Extract products, quantities, unit of measure, and customer/company name.

    Each item returned has shape: {"product": str, "quantity": float, "unit": str}
    where unit ∈ {"LB","UND","CAJA","ROLLO","KG",""} ("" = cliente no lo especificó).

    History context: ONLY last 3 messages. Anything older risks "history
    poisoning" — the LLM picking up products from a previous (already closed)
    cotización and mixing them into the current one. Daniel reported this:
    EST-004819 for "aceites y derivados" was tagged with `not_found = electrodo
    7018 2.4 mm` from a previous unrelated quote attempt.

    Truncate history at any closing message — if a recent assistant message
    contains "cotización confirmada" / "cotización dejada en pendiente" /
    "no pude ubicar", we stop walking back further: those mark a clean break
    from a previous quote.
    """
    recent_ctx = ""
    closing_markers = (
        "cotización confirmada", "cotización dejada en pendiente",
        "perfecto, cotización", "cotización rechazada", "cotización cancelada",
    )
    # Walk back at most 3 messages from the end, stopping early on a closing marker.
    truncated: list = []
    for m in reversed(history[-6:]):
        content = m.get("content", "") or ""
        if m.get("role") == "assistant" and any(mk in content.lower() for mk in closing_markers):
            # Anything BEFORE this message is from an old quote — drop it.
            break
        truncated.append(m)
        if len(truncated) >= 3:
            break
    truncated.reverse()
    for m in truncated:
        role = "Cliente" if m["role"] == "user" else "Bot"
        recent_ctx += f"{role}: {m['content'][:300]}\n"

    prompt = (
        "Analiza la conversación y extrae:\n"
        "1. Los PRODUCTOS que el cliente quiere cotizar EN ESTE MENSAJE (no traigas productos de cotizaciones anteriores ya cerradas — solo lo que el cliente pide AHORA o aclara del mensaje inmediatamente anterior)\n"
        "2. Las CANTIDADES de cada producto\n"
        "3. La UNIDAD DE MEDIDA que pide el cliente para cada producto\n"
        "4. El NOMBRE o EMPRESA para la cotización (si el cliente dijo 'a nombre de X' o 'para la empresa X')\n\n"
        "⚠️ EXHAUSTIVIDAD CRÍTICA — MUY IMPORTANTE:\n"
        "Si el cliente pide 4 productos diferentes, devolvé los 4. Si pide 7, devolvé los 7.\n"
        "NO omitas el último item por brevedad. NO resumas. NO agrupes.\n"
        "Recorrá el mensaje del PRINCIPIO al FINAL — especialmente notas de voz, donde el último\n"
        "item suele estar al final del audio y el modelo tiende a olvidarlo. Cuenta los productos\n"
        "antes de cerrar el JSON: si el cliente listó '1) ... 2) ... 3) ... 4) ...', devolvé 4 entries.\n\n"
        "REGLAS PARA LA UNIDAD (campo `unit`):\n"
        "- 'libra', 'libras', 'lb', 'lbs', 'pound' → \"LB\"\n"
        "- 'unidad', 'unidades', 'und', 'suelto', 'por electrodo', 'pieza', 'pza' → \"UND\"\n"
        "- 'caja', 'cajas' → \"CAJA\"\n"
        "- 'rollo', 'rollos' → \"ROLLO\"\n"
        "- 'kilo', 'kilos', 'kg' → \"KG\"\n"
        "- Si el cliente NO especificó la unidad, devuelve \"\" (string vacío).\n"
        "- NUNCA inventes la unidad — si hay duda, devuelve \"\".\n"
        "- Los ELECTRODOS de soldadura (6010, 6011, 6013, 7018, 7024, E308, E309, E316, Everwear, NI-55, NI-99, etc.) se venden por LIBRA por defecto. Solo los electrodos de TUNGSTENO (TIG) se venden por UND.\n\n"
        "⚠️ MICROALAMBRE / MIG vs ELECTRODO — clasificación CRÍTICA (v29.6):\n"
        "Si el cliente menciona alguno de estos alloys o keywords, ES MICROALAMBRE (rollo), NO electrodo revestido:\n"
        "  • E71T-GS, E71T, E71TGS  → MIG flux-cored gasless\n"
        "  • ER70S-6, ER70S-3, ER70S-7 → MIG cobrizado para acero\n"
        "  • ER308L, ER309L, ER316L → MIG inox\n"
        "  • ER4043, ER5356 → MIG aluminio\n"
        "  • 'microalambre', 'fluxcore', 'flux cored', 'cobrizado', 'FCAW', 'GMAW' → siempre MIG\n"
        "  • 'Chromium', '600 HT' → alambres overlay (rollo)\n"
        "Para estos productos: unit='ROLLO' (por defecto) y NO uses prefijo 'electrodo' en `product`.\n"
        "Diámetros de MIG son decimal-inch (0.024, 0.030, 0.035, 0.040, 0.045) o mm fino (0.6, 0.8, 0.9, 1.0, 1.2 mm). Si ves esos diámetros, casi siempre es MIG.\n"
        "Diámetros de ELECTRODO revestido son fracciones (1/16, 5/64, 3/32, 1/8, 5/32, 3/16, 1/4) o mm grueso (≥ 1.6 mm). Solo esos van como 'electrodo' + unit='LB'.\n"
        "Ejemplos:\n"
        "  • 'e71t-gs 0.8 mm 10 lbs' → product='E71T-GS 0.030 10 LBS' quantity=1 unit='ROLLO'\n"
        "  • 'microalambre 0.035 cobrizado 11 lbs' → product='microalambre ER70S-6 0.035 11 LBS' quantity=1 unit='ROLLO'\n"
        "  • 'electrodo 7018 1/8 50 lbs' → product='electrodo 7018 1/8 50 LBS' quantity=1 unit='CAJA' (caja de 50 lbs)\n\n"
        "OTRAS REGLAS:\n"
        "- Un nombre de empresa (como 'Proenco', 'ACSA', etc.) NO es un producto — es el destinatario.\n"
        "- Si el cliente dijo 'de 10' o 'quiero 10', es la cantidad del producto mencionado en el MISMO o el ANTERIOR mensaje. NO arrastres productos de hace varias cotizaciones.\n"
        "- IGNORA productos que aparecen sólo en el contexto si fueron parte de una cotización anterior ya cerrada (no se confunden con la actual). El historial te sirve para entender el FLUJO, no para acumular productos.\n"
        "\n"
        "⚠️ REGLA CRÍTICA — customer_name SOLO si es claramente un NOMBRE DE EMPRESA O PERSONA:\n"
        "El campo `customer_name` SOLO se llena cuando el cliente explícitamente diga:\n"
        "  • 'a nombre de [X]'\n"
        "  • 'facturar a [X]'\n"
        "  • 'para la empresa [X]'\n"
        "  • 'mi empresa es [X]'\n"
        "  • 'soy de [X]'\n"
        "  • 'represento a [X]'\n"
        "  • presenta RTN/cedula con un nombre\n"
        "\n"
        "NUNCA confundas correcciones de productos con nombres de cliente. Si el\n"
        "cliente dice cosas como 'son boquillas de 1/8', 'no, eran de 0.035',\n"
        "'eran electrodos de 7018', 'no es 11, es 33 lbs', ESO ES UNA CORRECCIÓN\n"
        "DE PRODUCTO — el customer_name debe quedar VACÍO (\"\").\n"
        "\n"
        "Reglas de validez para customer_name:\n"
        "  ✗ Si contiene números (excepto en nombres de empresa típicos como 'Proenco 2', 'AC 7000')\n"
        "  ✗ Si contiene términos técnicos: boquilla, electrodo, alambre, careta, guante,\n"
        "    chaqueta, mig, tig, lbs, libra, libras, mm, pulgada, rollo, caja\n"
        "  ✗ Si contiene fracciones: 1/8, 1/4, 3/32, 0.035, etc.\n"
        "  ✗ Si empieza con preposición ('de', 'para', 'con', 'sin', 'en')\n"
        "  ✗ Si es muy corto (1-2 caracteres)\n"
        "  ✗ Si empieza con 'no' / 'si' (correcciones)\n"
        "  ✗ Si es la palabra 'cliente' o 'persona' (genéricos)\n"
        "Si en duda, DEJÁ customer_name VACÍO. Es mejor pedirle el nombre que poner uno falso.\n"
        "\n"
        "⚠️ PESO DEL ROLLO/SPOOL — REGLA CRÍTICA (bug v24-v25):\n"
        "Cuando el cliente describe la PRESENTACIÓN/EMPAQUE de un rollo, ese\n"
        "peso es PARTE DEL PRODUCTO, no la cantidad. Ejemplos:\n"
        "  • 'ROLLO DE MICROALAMBRE MIG 0.035 X 33LB RF56-ER70S-6'\n"
        "     → product='microalambre ER70S-6 0.035 33 LBS' quantity=1 unit='ROLLO'\n"
        "     (el '33LB' es el peso del rollo — la presentación; NO la cantidad.)\n"
        "  • '2 rollos de microalambre 0.045 de 11 lbs'\n"
        "     → product='microalambre 0.045 11 LBS' quantity=2 unit='ROLLO'\n"
        "  • '5 cajas de electrodo 6011 1/8 de 50 lbs c/u'\n"
        "     → product='electrodo 6011 1/8 50 LBS' quantity=5 unit='CAJA'\n"
        "Patrón general: si hay un peso pegado al producto (con 'X', 'de', 'por'\n"
        "o sin separador como '33LB'), MANTÉN el peso EN el campo product, en\n"
        "formato 'N LBS' (con espacio). Solo es cantidad+unidad cuando el\n"
        "cliente claramente pide 'quiero N libras DE algo' (sin que el peso\n"
        "describa el empaque). Si dudás, dejá el peso en product.\n"
        "\n"
        "⚠️ NO RESUMAS el producto: si el cliente da specs como '0.035', '33 LB',\n"
        "'RF56', 'ER70S-6', 'LINCOLN', preserválas TODAS en el campo product —\n"
        "el matcher las usa para discriminar variants del catálogo.\n\n"
        f"Conversación reciente:\n{recent_ctx}\n"
        f"Mensaje actual: {text}\n\n"
        "Responde SOLO con JSON válido en este formato:\n"
        '{"items": [{"product": "electrodo 6010 1/8", "quantity": 10, "unit": "LB"}], "customer_name": "Proenco"}\n'
        'Si no hay productos claros: {"items": [], "customer_name": ""}'
    )
    try:
        resp = claude.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=2000,  # v20: was 500 — long audios with 4-7 items were
            # truncating the JSON mid-array, dropping the final item silently.
            messages=[{"role": "user", "content": prompt}],
        )
        content = resp.content[0].text.strip()
        match = re.search(r'\{.*\}', content, re.DOTALL)
        if match:
            parsed = json.loads(match.group())
            items = parsed.get("items", [])
            log_action("QuoteAgent", "extract_items_count",
                       f"items={len(items)} text_len={len(text)}")
            # Backfill: if Haiku forgot the unit but the product looks like an
            # electrode, default to LB (welding electrodes are always LB unless
            # tungsten). Tungsten → UND.
            #
            # v29.6: MICROALAMBRE / MIG → ROLLO. Antes el bot tomaba "electrodo
            # E71T-GS 0.8 mm de 10 libras" → unit=LB, lo que filtraba el rollo
            # 10 LBS A.A. (unit=ROLLO) del catálogo y devolvía "no encontrado".
            # Discriminamos por alloy (E71T-GS, ER70S-6, ER308L...) o por
            # diámetro decimal-inch típico de MIG (0.030/0.035/0.045) o por mm
            # < 1.6 (todo lo más fino que el 1/16" es microalambre).
            for it in items:
                if not it.get("unit"):
                    pname = (it.get("product") or "").lower()
                    if "tungsteno" in pname or "tig" in pname:
                        it["unit"] = "UND"
                    elif _looks_like_microalambre(pname):
                        it["unit"] = "ROLLO"
                    elif any(k in pname for k in (
                        "electrodo", "6010", "6011", "6013", "7018", "7024",
                        "everwear", "ni-55", "ni55", "ni-99", "ni99",
                        "e308", "e309", "e316", "e310", "e312",
                    )):
                        it["unit"] = "LB"
                # v29.6: si Haiku puso "electrodo" en el nombre PERO el resto
                # del nombre es claramente microalambre (E71T-GS, ER70S-6 con
                # diámetro decimal), corregir el unit a ROLLO. Cliente pide
                # "electrodo E71T-GS 0.8mm" → realmente es MICROALAMBRE.
                elif it.get("unit") == "LB":
                    pname = (it.get("product") or "").lower()
                    if "electrodo" in pname and _looks_like_microalambre(pname):
                        log_action("QuoteAgent", "unit_corrected_microalambre",
                                   f"'{pname[:60]}' LB → ROLLO")
                        it["unit"] = "ROLLO"
                        # Limpiar el prefijo "electrodo" para que el matcher
                        # busque microalambre en el catálogo.
                        it["product"] = re.sub(
                            r"^\s*electrodos?\s+", "", it.get("product", ""),
                            flags=re.IGNORECASE,
                        ).strip()
            customer_name = parsed.get("customer_name", "")
            # v28.2 — defense in depth: validate customer_name programmatically
            # in case Haiku ignores the prompt rule. Reject anything that looks
            # like a product description, correction, or technical spec.
            customer_name = _sanitize_customer_name(customer_name)
            return items, customer_name
    except Exception as e:
        log_action("QuoteAgent", "extract_error", str(e))
    return [], ""


# v28.2: lookalike-token blocker to prevent product specs being saved as
# customer names. Real bug: client said "son boquillas de 1/8" as a correction
# and the LLM extracted "boquillas de 1/8" as customer_name, then created a
# Zoho contact with that garbage name.
_NAME_FORBIDDEN_TOKENS = {
    "boquilla", "boquillas", "electrodo", "electrodos", "alambre", "alambres",
    "careta", "caretas", "guante", "guantes", "chaqueta", "chaquetas",
    "mig", "tig", "smaw", "gmaw", "lbs", "libra", "libras", "lb",
    "kg", "kilo", "kilos", "rollo", "rollos", "caja", "cajas",
    "mm", "pulgada", "pulgadas", "und", "unidad", "unidades",
    "tobera", "toberas", "difusor", "tip", "tips",
    "regulador", "reguladores", "manometro", "manómetro",
    "antorcha", "antorchas", "kit", "set",
    "6010", "6011", "6013", "7014", "7018", "7024", "8018", "9018",
    "0.035", "0.030", "0.045", "1/8", "1/4", "3/32", "5/32", "3/16",
    "no", "si", "no,", "si,", "claro", "ok", "vale",
    "cliente", "persona",
}
_FRACTION_RE_V28 = re.compile(r"\b\d+/\d+\b|\b0\.\d+\b")


def _sanitize_customer_name(name: str) -> str:
    """Returns name unchanged if it looks like a real customer/company name;
    otherwise returns empty string. Conservative — better to ask for the name
    again than to save garbage in Zoho contacts.
    """
    if not name or not name.strip():
        return ""
    n = name.strip()
    if len(n) < 3:
        log_action("QuoteAgent", "name_rejected_too_short", n)
        return ""
    # Reject if any forbidden token appears as a word in the name
    low_words = re.findall(r"\b\S+\b", n.lower())
    for tok in low_words:
        if tok in _NAME_FORBIDDEN_TOKENS:
            log_action("QuoteAgent", "name_rejected_product_token", f"'{n}' had '{tok}'")
            return ""
    # Reject if it contains a fraction or decimal (technical spec)
    if _FRACTION_RE_V28.search(n):
        log_action("QuoteAgent", "name_rejected_spec", n)
        return ""
    # Reject names that start with prepositions (likely a fragment, not a name)
    if low_words and low_words[0] in {"de", "del", "para", "con", "sin", "en", "por", "a"}:
        log_action("QuoteAgent", "name_rejected_preposition_start", n)
        return ""
    # Reject if it's mostly digits
    digit_chars = sum(1 for c in n if c.isdigit())
    if digit_chars > len(n) * 0.4:
        log_action("QuoteAgent", "name_rejected_mostly_digits", n)
        return ""
    return n


def zoho_search_item_for_quote(product_name: str,
                               requested_unit: str = "") -> dict | None:
    """Match a natural-language product description against the full Zoho catalog using AI.

    `requested_unit` (e.g. "LB", "UND") is passed down to the matcher so that
    items with a different unit of measure are excluded. This is the core fix
    for the lbs-vs-unidades bug.

    Falls back to raw search_text + unit filter if the AI matcher returns nothing.
    """
    req_unit = _normalize_unit(requested_unit)
    catalog = fetch_zoho_catalog()
    if catalog:
        matched = match_product_to_catalog(product_name, catalog,
                                           requested_unit=req_unit)
        if matched:
            return {
                "item_id": matched.get("item_id", ""),
                "name":    matched.get("item_name", ""),
                "rate":    matched.get("rate", 0.0),
                "unit":    matched.get("unit", ""),
            }
    # Fallback: direct Zoho search, then filter client-side by unit if given
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return None
    try:
        r = httpx.get(
            "https://www.zohoapis.com/books/v3/items",
            params={"organization_id": ZOHO_ORG_ID, "search_text": product_name, "filter_by": "Status.Active"},
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            timeout=8,
        )
        items = r.json().get("items", [])
        if req_unit:
            preferred = [i for i in items
                         if _normalize_unit(i.get("unit", "")) == req_unit]
            if preferred:
                items = preferred
        if items:
            # v26 FIX bug 33LBS rollo: ANTES tomaba items[0] sin re-ranking → si
            # Zoho devolvía un 11-LBS variant primero, ganaba aunque el cliente
            # pidió 33 LBS. Re-aplicar _prefilter_catalog para que los tokens de
            # peso/diámetro ganen sobre el orden arbitrario de Zoho.
            try:
                ranked = _prefilter_catalog(product_name, items, top_n=5)
                i = ranked[0] if ranked else items[0]
            except Exception:
                i = items[0]
            return {"item_id": i.get("item_id", ""), "name": i.get("item_name", ""),
                    "rate": i.get("rate", 0.0), "unit": i.get("unit", "")}
    except Exception as e:
        log_action("ZohoAPI", "quote_search_error", str(e))
    return None


# v29.6: soft-match de presentaciones. Cuando el matcher EXACTO falla, busca
# variantes del MISMO alloy+diámetro pero con peso/presentación distinta.
# Ejemplo: cliente pide "E71T-GS 0.030 5 LBS" (no existe) → devuelve los
# variants en 2 LBS, 2.2 LBS, 10 LBS y 11 LBS.
_WEIGHT_TOKEN_RE_V296 = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:lbs?|libras?|kg|kilos?)\b",
    re.IGNORECASE,
)


def _find_alternative_presentations(
    product_name: str,
    max_alternatives: int = 5,
) -> list[dict]:
    """v29.6: Cuando un producto NO se encontró con la presentación pedida,
    devolver variantes del mismo alloy+diámetro con presentaciones distintas.

    Ejemplo:
      product_name = "E71T-GS 0.030 5 LBS" (no existe en catálogo)
      → devuelve:
        [
          {"item_name": "MICROALAMBRE E71T-GS 0.030\"(0.8mm) 10 LBS A.A.", "rate": 1045.44, ...},
          {"item_name": "MICROALAMBRE E71T-GS 0.030\" 2 LBS A.A.", "rate": 298.13, ...},
          ...
        ]

    Devuelve lista vacía si:
      - El query NO menciona ningún peso (no aplica soft-match)
      - No se encontró NADA del mismo alloy+diámetro
    """
    if not product_name:
        return []
    # Si el query no menciona peso, este soft-match no aplica
    if not _WEIGHT_TOKEN_RE_V296.search(product_name):
        return []

    catalog = fetch_zoho_catalog()
    if not catalog:
        return []

    # Quitar el peso del query para que el prefilter rankee por alloy+diámetro
    no_weight = _WEIGHT_TOKEN_RE_V296.sub("", product_name).strip()
    no_weight = re.sub(r"\s+", " ", no_weight)

    # Necesitamos al menos 2 tokens significativos en el query sin peso para
    # que las alternativas sean confiables (alloy + diámetro)
    base_tokens = set(_query_tokens(no_weight))
    if len(base_tokens) < 2:
        return []

    focused = _prefilter_catalog(no_weight, catalog, top_n=20)
    if not focused:
        return []

    alternatives = []
    seen_names = set()
    for item in focused:
        name = item.get("item_name") or ""
        if not name:
            continue
        # Solo items con precio cargado (sino el cliente verá L0.00 cuando elija)
        rate = float(item.get("rate") or 0)
        if rate <= 0:
            continue
        # Verificar que el item realmente comparte ≥2 tokens del alloy+diámetro
        item_tokens = set(_query_tokens(name))
        overlap = base_tokens & item_tokens
        if len(overlap) < 2:
            continue
        # Dedupe por nombre normalizado
        key = name.strip().lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        alternatives.append({
            "item_id":   item.get("item_id", ""),
            "item_name": name,
            "sku":       item.get("sku", ""),
            "rate":      rate,
            "unit":      item.get("unit", ""),
        })
        if len(alternatives) >= max_alternatives:
            break

    if alternatives:
        log_action("ZohoAPI", "soft_match_alternatives",
                   f"query='{product_name[:50]}' found={len(alternatives)} "
                   f"top='{alternatives[0]['item_name'][:50]}'")
    return alternatives


_LEGAL_FORM_TOKENS = {
    "sa", "s.a.", "s.a", "cv", "c.v.", "c.v", "srl", "s.r.l.", "s.r.l",
    "ltda", "ltd", "inc", "co", "sas", "spa",
}
_STOP_TOKENS = {
    "de", "del", "la", "el", "los", "las", "y", "e", "por", "con", "para",
    "the", "of", "and",
}
_NORMALIZE_RE = re.compile(r"[^\w\s]+", re.UNICODE)


def _normalize_for_match(s: str) -> str:
    """Normalize a name for token-based comparison.

    v28.3 BUG FIX (jun-2026, Daniel reportó caso real):
    Cliente mandó nombre "Asociación Aloysius" (con acento). En Zoho ya existe
    "Asociacion Aloysius" (sin acento). Antes _normalize_for_match no removía
    acentos → 'asociacion' nunca matcheaba 'asociación' → score=0 → bot creó
    un NUEVO contacto duplicado. Ahora aplicamos _strip_accents primero para
    que ambas formas converjan a la misma representación.
    """
    s = _strip_accents((s or "").lower())
    s = _NORMALIZE_RE.sub(" ", s)
    return " ".join(s.split())


def _significant_tokens(s: str) -> set[str]:
    """Tokens we use to compare names: lowercase, no punct, drop legal forms
    and Spanish stop-words. 'AZUCARERA DEL NORTE' → {'azucarera', 'norte'}."""
    norm = _normalize_for_match(s)
    return {
        t for t in norm.split()
        if len(t) >= 2 and t not in _LEGAL_FORM_TOKENS and t not in _STOP_TOKENS
    }


def _match_score(query_tokens: set[str], candidate: str) -> float:
    """Score a candidate name 0.0–1.0 by token overlap + sequence ratio.

    v26 FIX bug duplicate "hidalgo e hidalgo": antes era 100% coverage
    (overlap/query_tokens) lo cual es asimétrico. Si query='hidalgo' (1 tok) y
    candidato='HIDALGO E HIDALGO HONDURAS S.A.' → score=1.0, PERO cualquier otro
    contacto con 'hidalgo' (ej. JUAN HIDALGO) también daba 1.0 → empate → gap=0
    → no confident → bot creaba duplicado. Ahora mezcla coverage + Jaccard +
    SequenceMatcher para penalizar nombres totalmente distintos y dar gaps reales.
    """
    if not query_tokens:
        return 0.0
    cand_tokens = _significant_tokens(candidate)
    if not cand_tokens:
        return 0.0
    overlap = query_tokens & cand_tokens
    if not overlap:
        return 0.0
    coverage = len(overlap) / len(query_tokens)
    jaccard = len(overlap) / len(query_tokens | cand_tokens)
    try:
        from difflib import SequenceMatcher
        seq = SequenceMatcher(
            None,
            _normalize_for_match(" ".join(sorted(query_tokens))),
            _normalize_for_match(candidate),
        ).ratio()
    except Exception:
        seq = 0.0
    # Weighted blend · coverage dominates (matches must contain all query tokens),
    # jaccard breaks ties (penalizes candidates con extras), seq tames false-positives.
    score = 0.5 * coverage + 0.3 * jaccard + 0.2 * seq
    # Substring bonus: si el candidato contiene el query como substring contiguo,
    # boost de 0.15 (ej. "hidalgo e hidalgo" en "HIDALGO E HIDALGO HONDURAS").
    if _normalize_for_match(" ".join(sorted(query_tokens))) in _normalize_for_match(candidate):
        score = min(1.0, score + 0.15)
    return score


def _authorize_pricebook(from_phone: str, customer_name: str) -> tuple[str, bool, str]:
    """Anti-impersonation gate. Before applying a customer-specific pricebook
    (Aceydesa, Standard Fruit, Azucarera del Norte, etc.) we ask the console
    if `from_phone` is allowed to quote 'a nombre de {customer_name}'.

    Returns (effective_customer_name, downgraded, message_to_send_back).
      - effective_customer_name : el nombre que debemos usar en la cotización.
      - downgraded              : True si tuvimos que pasar a Consumidor Final.
      - message_to_send_back    : aviso al cliente (puede ser '').

    Reglas:
      • TRUSTED_NUMBERS internos: siempre pasan (devuelve customer_name tal cual).
      • Cualquier otro: consultamos el console; si decision='deny' →
        downgrade a 'Consumidor Final' y aviso al cliente.
      • Si la consulta falla o decision='no_customer' / 'apply' → pasa.
    """
    if is_trusted_number(from_phone):
        return customer_name, False, ""
    if not customer_name or customer_name.strip().lower() in ("", "consumidor final"):
        return customer_name or "Consumidor Final", False, ""
    if not CONSOLE_API_URL or not INTERNAL_API_TOKEN:
        # Sin console accesible no hay tabla de whitelist — fallback abierto
        # para no romper bot en dev.
        return customer_name, False, ""
    try:
        r = httpx.get(
            f"{CONSOLE_API_URL}/internal/customers/authorize-check",
            params={"phone": from_phone, "customer_name": customer_name},
            headers={"X-Internal-Token": INTERNAL_API_TOKEN},
            timeout=5,
        )
        if r.status_code != 200:
            return customer_name, False, ""
        data = r.json() or {}
        decision = data.get("decision", "")
        if decision == "deny":
            real_name = data.get("customer_name", customer_name)
            log_action(
                "AntiImpersonation", "denied",
                f"phone={from_phone} requested='{customer_name}' matched='{real_name}'",
            )
            msg = (
                f"Para cotizar a nombre de *{real_name}* necesito que me escriba "
                f"alguien autorizado de la empresa. Mientras tanto le hago la "
                f"cotización con precio de lista."
            )
            return "Consumidor Final", True, msg
    except Exception as e:
        log_action("AntiImpersonation", "error", str(e)[:200])
    return customer_name, False, ""


def zoho_get_or_create_customer(name: str, phone: str) -> str | None:
    """Return contact_id for the given customer name.

    Matching strategy (in order):
      1) Exact case-insensitive match on contact_name.
      2) Fuzzy match: rank candidates by significant-token overlap against the
         input name. Stop-words ("de", "la", "y") and legal forms ("S.A.",
         "C.V.", "SRL") are stripped before comparison. Pick the best match if
         score ≥ 0.6 AND it's the unique top candidate.
      3) Otherwise create a new contact.

    The previous version used `contact_name_contains` (which doesn't always
    work in Zoho's API) and fell back to creating duplicates whenever the
    user's reply was a slightly different spelling of an existing customer
    (e.g. "Enercom" vs "ENERCOM S.A.").
    """
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return None
    clean_name = (name or "").strip()
    if not clean_name:
        return None
    # v31.8: alias de clientes también en cotizaciones ("Azunosa" en el
    # membrete de un correo → AZUCARERA DEL NORTE, no un cliente nuevo)
    _alias = CLIENT_ALIASES.get(_strip_accents(clean_name).lower())
    if _alias:
        log_action("ZohoAPI", "customer_alias", f"{clean_name} → {_alias}")
        clean_name = _alias
    query_tokens = _significant_tokens(clean_name)
    # If the name reduced to no significant tokens (e.g. only legal forms),
    # fall back to a less-stripped token set so search isn't empty.
    if not query_tokens:
        query_tokens = set(_normalize_for_match(clean_name).split())

    # 1) Search using `search_text` (more reliable than `contact_name_contains`).
    # Use the FIRST significant token as the primary search anchor; we'll rank
    # candidates ourselves below.
    primary_token = sorted(query_tokens, key=len, reverse=True)[0] if query_tokens else clean_name
    try:
        r = httpx.get(
            "https://www.zohoapis.com/books/v3/contacts",
            params={
                "organization_id": ZOHO_ORG_ID,
                "search_text": primary_token,
                "per_page": 50,
            },
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            timeout=10,
        )
        contacts = r.json().get("contacts", []) if r.status_code == 200 else []

        # 1a) Exact case-insensitive match on contact_name
        clean_lower = clean_name.lower()
        for c in contacts:
            if c.get("contact_name", "").strip().lower() == clean_lower:
                cid = c.get("contact_id")
                log_action("ZohoAPI", "customer_match_exact", f"{clean_name} → {cid}")
                return cid

        # 1b) Fuzzy ranked match on significant tokens
        scored = []
        for c in contacts:
            cname = c.get("contact_name", "")
            if not cname:
                continue
            score = _match_score(query_tokens, cname)
            if score > 0:
                scored.append((score, cname, c.get("contact_id")))
        scored.sort(reverse=True)

        if scored:
            top_score, top_name, top_cid = scored[0]
            # Require min score 0.6 (i.e. ≥60% of query tokens are in candidate).
            # AND a clear gap from the runner-up — even for "perfect" 1.0
            # matches, if there's a tie ("Azucarera" → AZUCARERA CHOLUTECA AND
            # AZUCARERA DEL NORTE both score 1.0), we should NOT auto-pick.
            second_score = scored[1][0] if len(scored) > 1 else 0.0
            gap = top_score - second_score
            confident = top_score >= 0.6 and gap >= 0.2
            # Tighter rule for very-high scores: still require gap ≥ 0.1
            if top_score >= 0.9 and gap >= 0.1:
                confident = True
            if confident:
                log_action(
                    "ZohoAPI", "customer_match_fuzzy",
                    f"'{clean_name}' → '{top_name}' (score={top_score:.2f}, runner_up={second_score:.2f})",
                )
                return top_cid
            else:
                log_action(
                    "ZohoAPI", "customer_match_ambiguous",
                    f"'{clean_name}': top='{top_name}' ({top_score:.2f}) vs runner_up ({second_score:.2f}) — creating new",
                )
        else:
            log_action("ZohoAPI", "customer_no_search_results", f"'{clean_name}' (token={primary_token})")
    except Exception as e:
        log_action("ZohoAPI", "customer_search_error", str(e))
    # 2) Create new
    try:
        payload = {
            "contact_name": clean_name,
            "contact_type": "customer",
            "billing_address": {"city": "San Pedro Sula", "country": "Honduras"},
            "shipping_address": {"city": "San Pedro Sula", "country": "Honduras"},
        }
        if phone:
            payload["contact_persons"] = [{
                "first_name": clean_name[:100],
                "phone": phone,
                "mobile": phone,
                "is_primary_contact": True,
            }]
        r = httpx.post(
            "https://www.zohoapis.com/books/v3/contacts",
            params={"organization_id": ZOHO_ORG_ID},
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        if r.status_code in (200, 201):
            cid = r.json().get("contact", {}).get("contact_id")
            if cid:
                log_action("ZohoAPI", "customer_created", f"{clean_name} → {cid}")
                return cid
        log_action("ZohoAPI", "customer_create_error",
                   f"status={r.status_code} body={r.text[:250]}")
    except Exception as e:
        log_action("ZohoAPI", "customer_create_exc", str(e))
    return None


# ─── ZOHO PDF TEMPLATES ─────────────────────────────────────────────────────
# Daniel maintains two estimate templates in Zoho Books. Most clients use the
# default (COTI). A few specific clients ALWAYS need the PROFORMA template
# (their AP / accounting requires that specific layout).
ZOHO_TEMPLATE_DEFAULT  = "5751229000000198905"   # COTI
ZOHO_TEMPLATE_PROFORMA = "5751229000010418240"   # PROFORMA

# contact_ids that should always receive PROFORMA. Hardcoded — Daniel can
# extend the set as more clients require this. (We could later move this to
# a Zoho custom field on each contact, but for ~6 clients hardcoding is fine.)
SPECIAL_TEMPLATE_BY_CONTACT: dict[str, str] = {
    # Aceites y Derivados S.A. (ACEYDESA) — siempre PROFORMA
    "5751229000000359737": ZOHO_TEMPLATE_PROFORMA,
    # Standard Fruit de Honduras — las 5 sucursales registradas usan PROFORMA
    "5751229000000533197": ZOHO_TEMPLATE_PROFORMA,  # LA C
    "5751229000000385909": ZOHO_TEMPLATE_PROFORMA,  # LA CEIBA
    "5751229000000533263": ZOHO_TEMPLATE_PROFORMA,  # PTO
    "5751229000000385921": ZOHO_TEMPLATE_PROFORMA,  # PTO CASTILLA
    "5751229000000385933": ZOHO_TEMPLATE_PROFORMA,  # PTO CORTES
}


def _template_id_for_customer(customer_id: str | None) -> str | None:
    """Return template_id to use for this customer, or None to let Zoho pick
    the org default. Override only when the contact_id is in the special list."""
    if customer_id and customer_id in SPECIAL_TEMPLATE_BY_CONTACT:
        return SPECIAL_TEMPLATE_BY_CONTACT[customer_id]
    return ZOHO_TEMPLATE_DEFAULT


# v31.3: los MICROALAMBRES se cotizan POR ROLLO (pedido Daniel 03-nov). El
# item vive en LB en Zoho, pero el cliente piensa en rollos: si la cantidad
# en libras es múltiplo exacto del peso del rollo (del nombre, '33 LBS.'),
# la línea sale en la unidad ROLLO del propio item (unit_conversions de
# Zoho), con tarifa por rollo — igual que la conversión de unidad del UI de
# Books. Solo microalambres; electrodos por libra quedan igual.
# v32.3 (11-dic): el servicio se reinició por pasarse del límite de memoria de
# Render. Los cachés de facturas de venta, facturas de proveedor y órdenes de
# compra guardaban el JSON COMPLETO de cada documento (~90 KB en memoria cada
# uno) y nunca se vaciaban: cada consulta de ventas o costos sumaba hasta 120-
# 200 documentos. Ahora se guarda solo lo que el código usa (~1-2 KB) y cada
# caché tiene tope: al llenarse sale el más viejo.
_DOC_KEEP_KEYS = (
    "date", "status", "currency_code", "exchange_rate", "sub_total", "total",
    "vendor_id", "vendor_name", "customer_id", "customer_name",
    "bill_id", "bill_number", "invoice_id", "invoice_number",
    "purchaseorder_id", "purchaseorder_number",
)
_DOC_LINE_KEEP_KEYS = ("item_id", "name", "unit", "quantity", "rate", "item_total")
_DOC_EXTRA_KEY_RE = re.compile(r"landed|charge|expense", re.IGNORECASE)
_RAW_KEYS_LOGGED: set = set()


def _slim_zoho_doc(det: dict, kind: str = "") -> dict:
    """Versión liviana de un documento de Zoho (factura, bill, OC) para caché."""
    if not isinstance(det, dict) or not det:
        return {}
    # Una sola vez por tipo: dejar en el log las llaves reales del documento
    # (sirve para afinar el costo liquidado sin tener que guardar todo).
    if kind and kind not in _RAW_KEYS_LOGGED:
        _RAW_KEYS_LOGGED.add(kind)
        keys = ",".join(sorted(det.keys()))
        for i in range(0, min(len(keys), 760), 190):
            log_action("ZohoAPI", f"{kind}_raw_keys", keys[i:i + 190])
    out = {k: det[k] for k in _DOC_KEEP_KEYS if k in det}
    for k, v in det.items():
        if k not in out and _DOC_EXTRA_KEY_RE.search(k):
            if isinstance(v, list):
                out[k] = v[:40]
            elif isinstance(v, (int, float, str)):
                out[k] = v
    out["line_items"] = [{k: li[k] for k in _DOC_LINE_KEEP_KEYS if k in li}
                         for li in (det.get("line_items") or []) if isinstance(li, dict)]
    return out


def _cache_put(store: dict, key, value, max_n: int) -> None:
    """Guarda en un dict usado como caché con tope: saca los más viejos."""
    store.pop(key, None)
    store[key] = value
    while len(store) > max_n:
        store.pop(next(iter(store)))


def _rss_mb() -> float:
    """Memoria residente del proceso en MB (Linux); 0 si no se puede leer."""
    try:
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6, 1)
    except Exception:
        return 0.0


_UOM_CACHE: dict = {}
_ROLLIFY_NAME_RE = re.compile(r"MICROALAMBRE", re.IGNORECASE)
_NAME_LBS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*LBS?\b", re.IGNORECASE)


def _item_unit_conversions(item_id: str) -> list:
    """unit_conversions del item (GET /items/{id}), cacheado 24 h."""
    if not item_id:
        return []
    cached = _UOM_CACHE.get(item_id)
    if cached is not None and cached["expires"] > time.time():
        return cached["list"]
    out = []
    token = get_zoho_access_token()
    if token and ZOHO_ORG_ID:
        try:
            r = httpx.get(f"https://www.zohoapis.com/books/v3/items/{item_id}",
                          params={"organization_id": ZOHO_ORG_ID},
                          headers={"Authorization": f"Zoho-oauthtoken {token}"},
                          timeout=10)
            if r.status_code == 200:
                out = r.json().get("item", {}).get("unit_conversions", []) or []
        except Exception as e:
            log_action("ZohoAPI", "uom_error", str(e)[:120])
    _cache_put(_UOM_CACHE, item_id, {"list": out, "expires": time.time() + 86400}, 600)
    return out


def _rollify_line_items(formatted: list[dict]) -> list[dict]:
    """Convierte líneas de microalambre de LB → ROLLO cuando la cantidad es
    un número exacto de rollos y el item tiene la conversión ROLLO en Zoho."""
    for li in formatted:
        name = li.get("name", "") or ""
        if not _ROLLIFY_NAME_RE.search(name):
            continue
        unit0 = (li.get("unit") or "LB").upper().strip().rstrip(".")
        if unit0 not in {"", "LB", "LBS", "LIBRA", "LIBRAS"}:
            continue
        m = _NAME_LBS_RE.search(name)
        if not m:
            continue
        roll_lbs = float(m.group(1))
        qty = float(li.get("quantity") or 0)
        if roll_lbs <= 0 or qty <= 0:
            continue
        k = qty / roll_lbs
        if abs(k - round(k)) > 1e-6 or round(k) < 1:
            continue  # libras sueltas → se queda en LB
        conv = next((c for c in _item_unit_conversions(li.get("item_id", ""))
                     if (c.get("target_unit") or "").strip().upper() == "ROLLO"
                     and abs(float(c.get("conversion_rate") or 0) - roll_lbs) < 0.01),
                    None)
        if not conv:
            continue
        li["quantity"] = int(round(k))
        li["rate"] = round(float(li.get("rate") or 0) * roll_lbs, 2)
        li["unit"] = "ROLLO"
        li["unit_conversion_id"] = conv.get("unit_conversion_id", "")
        log_action("ZohoAPI", "rollify",
                   f"{name[:45]} → {li['quantity']} ROLLO @ {li['rate']}")
    return formatted


def zoho_create_estimate(customer_name: str, customer_phone: str, line_items: list[dict]) -> dict | None:
    """Create a Zoho Books estimate. Requires customer_id, which we look up
    (or create) via zoho_get_or_create_customer.

    Selects PDF template based on customer: ACEYDESA + Standard Fruit (5
    sucursales) → PROFORMA; everyone else → COTI default. If Zoho rejects the
    template_id (returns 4xx), we retry once WITHOUT the template_id so the
    quote still gets created with the org default — never block the sale on
    a template config issue.
    """
    # v30.2: en test mode (backtest/debug) NO tocamos Zoho — dry-run que simula
    # el estimate y captura los line_items para evaluación del harness.
    if _is_test_mode():
        total = round(sum((li.get("rate") or 0) * (li.get("quantity") or 0)
                          for li in line_items) * 1.15, 2)
        if getattr(_TEST_STATE, "estimates", None) is not None:
            _TEST_STATE.estimates.append({
                "customer_name": customer_name, "phone": customer_phone,
                "line_items": line_items, "total": total,
            })
        log_action("ZohoAPI", "estimate_dryrun",
                   f"[TEST_MODE] {len(line_items)} items total=L{total:,.2f}")
        return {"estimate_id": f"TEST-{int(time.time() * 1000)}",
                "estimate_number": "TEST-DRYRUN", "total": total,
                "customer_id": "", "line_items": line_items}
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return None
    customer_id = zoho_get_or_create_customer(customer_name, customer_phone)
    if not customer_id:
        log_action("ZohoAPI", "estimate_no_customer", customer_name)
        return None
    formatted = [
        {"item_id": li["item_id"], "name": li["name"], "quantity": li["quantity"],
         "rate": li["rate"], "unit": li.get("unit", "")}
        for li in line_items
    ]
    formatted = _rollify_line_items(formatted)
    template_id = _template_id_for_customer(customer_id)
    payload = {
        "customer_id": customer_id,
        "line_items":  formatted,
        "notes":       f"Cotización vía WhatsApp — {customer_phone}",
        "terms":       "Precios incluyen ISV (15%). Válida por 15 días.",
    }
    if template_id:
        payload["template_id"] = template_id
    _sp = _salesperson_for(customer_phone)
    if _sp:
        payload["salesperson_id"] = _sp[0]
    try:
        r = httpx.post(
            "https://www.zohoapis.com/books/v3/estimates",
            params={"organization_id": ZOHO_ORG_ID},
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        # v32.1: si Zoho rechazara el vendedor (id borrado/inactivo), la
        # cotización sale igual, sin vendedor, y queda en el log.
        if (r.status_code == 400 and "salesperson_id" in payload
                and "salesperson" in r.text.lower()):
            log_action("ZohoAPI", "estimate_retry_no_salesperson",
                       f"{_sp[1]} id={_sp[0]} body={r.text[:160]}")
            payload.pop("salesperson_id", None)
            _sp = None
            r = httpx.post(
                "https://www.zohoapis.com/books/v3/estimates",
                params={"organization_id": ZOHO_ORG_ID},
                headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
                json=payload,
                timeout=15,
            )
        # Retry without template_id if Zoho rejected it — protects against
        # template-config issues (bad ID, deleted template) breaking the sale.
        if r.status_code == 400 and template_id and "template" in r.text.lower():
            log_action("ZohoAPI", "estimate_retry_no_template",
                       f"status=400 — retrying without template_id={template_id}")
            payload.pop("template_id", None)
            r = httpx.post(
                "https://www.zohoapis.com/books/v3/estimates",
                params={"organization_id": ZOHO_ORG_ID},
                headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
                json=payload,
                timeout=15,
            )
        if r.status_code in (200, 201):
            est = r.json().get("estimate", {})
            # v32.1: verificar que Zoho aplicó el vendedor. Si ignoró el id,
            # reintentar con el NOMBRE EXACTO del vendedor existente (Zoho lo
            # resuelve por nombre; al ser idéntico no crea uno nuevo).
            if _sp and est.get("estimate_id") and est.get("salesperson_id") != _sp[0]:
                try:
                    r2 = httpx.put(
                        f"https://www.zohoapis.com/books/v3/estimates/{est['estimate_id']}",
                        params={"organization_id": ZOHO_ORG_ID},
                        headers={"Authorization": f"Zoho-oauthtoken {token}",
                                 "Content-Type": "application/json"},
                        json={"customer_id": customer_id, "line_items": formatted,
                              "salesperson_name": _sp[1]},
                        timeout=15,
                    )
                    if r2.status_code == 200:
                        est = r2.json().get("estimate", {}) or est
                    log_action("ZohoAPI", "salesperson_by_name",
                               f"status={r2.status_code} → {est.get('salesperson_name') or '—'}")
                except Exception as e2:
                    log_action("ZohoAPI", "salesperson_by_name_error", str(e2)[:120])
            tpl_label = "PROFORMA" if template_id == ZOHO_TEMPLATE_PROFORMA else ("COTI" if template_id else "default")
            log_action("ZohoAPI", "estimate_created",
                       f"#{est.get('estimate_number')} for {customer_name} (cust_id={customer_id}) "
                       f"tpl={tpl_label} vendedor={est.get('salesperson_name') or '—'}")
            return est
        log_action("ZohoAPI", "estimate_error", f"status={r.status_code} body={r.text[:300]}")
    except Exception as e:
        log_action("ZohoAPI", "estimate_exception", str(e))
    return None


def zoho_update_estimate(estimate_id: str, customer_id: str, line_items: list[dict],
                         salesperson_id: str = "") -> dict | None:
    """Update an existing Zoho estimate's line_items. Returns the updated estimate
    on success, None on failure. Used by the post-quote confirmation flow when a
    trusted user corrects the items before final delivery."""
    # v30.2: dry-run en test mode (ver zoho_create_estimate).
    if _is_test_mode():
        log_action("ZohoAPI", "estimate_update_dryrun", f"[TEST_MODE] {estimate_id}")
        return {"estimate_id": estimate_id, "estimate_number": "TEST-DRYRUN",
                "total": round(sum((li.get("rate") or 0) * (li.get("quantity") or 0)
                                   for li in line_items) * 1.15, 2),
                "customer_id": customer_id, "line_items": line_items}
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID or not estimate_id:
        return None
    formatted = [
        {"item_id": li["item_id"], "name": li["name"], "quantity": li["quantity"],
         "rate": li["rate"], "unit": li.get("unit", "")}
        for li in line_items
    ]
    formatted = _rollify_line_items(formatted)
    payload = {
        "customer_id": customer_id,
        "line_items":  formatted,
    }
    if salesperson_id:       # v32.1: la corrección no debe perder el vendedor
        payload["salesperson_id"] = salesperson_id
    try:
        r = httpx.put(
            f"https://www.zohoapis.com/books/v3/estimates/{estimate_id}",
            params={"organization_id": ZOHO_ORG_ID},
            headers={"Authorization": f"Zoho-oauthtoken {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        if r.status_code == 200:
            est = r.json().get("estimate", {})
            log_action("ZohoAPI", "estimate_updated",
                       f"#{est.get('estimate_number')} items={len(formatted)}")
            return est
        log_action("ZohoAPI", "estimate_update_error",
                   f"status={r.status_code} body={r.text[:300]}")
    except Exception as e:
        log_action("ZohoAPI", "estimate_update_exception", str(e))
    return None


def zoho_get_estimate_pdf(estimate_id: str) -> bytes | None:
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return None
    try:
        r = httpx.get(
            f"https://www.zohoapis.com/books/v3/estimates/{estimate_id}",
            params={"organization_id": ZOHO_ORG_ID, "accept": "pdf"},
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
            timeout=20,
        )
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/pdf"):
            return r.content
    except Exception as e:
        log_action("ZohoAPI", "pdf_error", str(e))
    return None


def wa_upload_media(file_bytes: bytes, mime_type: str, filename: str,
                    to: str = "") -> str | None:
    """Sube media a la línea por la que se va a mandar (la del destinatario)."""
    pnid, token = _wa_line_for(to)
    url = f"https://graph.facebook.com/v22.0/{pnid}/media"
    headers = {"Authorization": f"Bearer {token}"}
    files = {
        "file": (filename, file_bytes, mime_type),
        "type": (None, mime_type),
        "messaging_product": (None, "whatsapp"),
    }
    try:
        r = httpx.post(url, headers=headers, files=files, timeout=30)
        media_id = r.json().get("id")
        log_action("WA_UPLOAD", "media", f"id={media_id} file={filename}")
        return media_id
    except Exception as e:
        log_action("WA_UPLOAD", "error", str(e))
    return None


def wa_send_document(to: str, file_bytes: bytes, filename: str, caption: str = ""):
    # v30.2: test mode → capturar en vez de subir/mandar por WhatsApp.
    if _is_test_mode():
        _TEST_STATE.capture.append({"to": to, "text": f"[DOCUMENTO: {filename}] {caption}".strip()})
        log_action("WA_SEND", f"doc→{to} [TEST_MODE]", filename)
        return {"test_mode": True}
    media_id = wa_upload_media(file_bytes, "application/pdf", filename, to=to)
    if not media_id:
        log_action("WA_SEND", "doc_upload_failed", filename)
        return None
    body = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "document",
        "document": {"id": media_id, "filename": filename, "caption": caption},
    }
    res = _wa_post(to, body)
    log_action("WA_SEND", f"doc→{to}", filename)
    return res


_QUOTE_AFFIRM_WORDS = {
    "si", "sí", "yes", "ok", "okay", "dale", "correcto", "perfecto", "vale",
    "claro", "asi", "así", "asi mismo", "así mismo", "esta bien", "está bien",
    "confirmado", "afirmativo", "exacto", "sip", "sale", "listo",
}
_QUOTE_NONAME_WORDS = {
    "no", "sin nombre", "no importa", "consumidor final", "ninguno",
    "no tengo", "ninguna", "anonimo", "anónimo", "no aplica",
}


# v20: when the bot asks "¿A nombre de quién?" the user sometimes replies with
# a CLARIFICATION about the products instead of a name — e.g. "son boquillas
# de corte", "es para soldar", "1-101- de acetileno". Without this check we
# silently accepted "son boquillas de corte" as the customer name and the
# Zoho estimate ended up tagged with that string. Detect technical tokens so
# we can route the message back through the item-resolution flow instead.
_TECH_CLARIF_RE = re.compile(
    r"\b("
    # v25: added "producto" / "rollo" / "microalambre" / "spool" because
    # customers sometimes reply to the "¿A nombre de quién?" prompt with a
    # product clarification like "de 33 libras es el producto" — those words
    # should never be saved as a customer name.
    r"boquilla|tip|punta|electrodo|alambre|microalambre|rollo|spool|"
    r"disco|guante|careta|"
    r"vidrio|regulador|man[oó]metro|antorcha|producto|"
    r"oxicorte|corte|soldar|soldadura|plasma|mig|tig|"
    r"acetileno|arg[oó]n|propano|"
    r"victor|harris|smith|cebora|hypertherm|panasonic|lincoln|"
    # MIG/TIG alloy specs: ER70S, ER80S, ER90S, ER308L, ER309L, ER316L,
    # ER70S-6, etc. — anchor on the prefix so e.g. "er70s-6" is detected.
    r"er[1-9]\d{2}[a-z]?-?\d*|er[7-9]0s-?\d?|"
    r"6010|6011|6013|6018|7018|7024|3[01]\d|"
    # Weight/quantity hints. lbs?/libras? both supported. Note: \b in the
    # outer group requires the unit to NOT be followed by a letter — that's
    # why "33 lb" (alone) matches but "33 libras" needs its own branch
    # (\b would fail between "lb" and "i").
    r"\d+/\d+|\d+\s*mm|\d+\s*lbs?|\d+\s*libras?|\d+\s*und|\d+-\d+-\d+"
    r")\b",
    re.IGNORECASE,
)

# Keywords that disambiguate boquilla type. Used to re-resolve ambiguous
# boquilla items in the Zoho catalog when the customer clarifies after the
# initial message.
_BOQUILLA_TYPE_HINTS = {
    "corte":     "para oxicorte",
    "oxicorte":  "para oxicorte",
    "1-101":     "para oxicorte 1-101",
    "soldar":    "para soldar",
    "soldadura": "para soldar",
    "plasma":    "para plasma",
    "mig":       "para mig",
    "tig":       "para tig",
    "gas":       "para gas",  # lowercase 'gas' alone — gpn / gas natural
    "gpn":       "para gpn",
}


def _looks_like_product_clarification(text: str) -> bool:
    """User probably gave a product clarification instead of a customer name.
    Examples that return True:
      "son boquillas de corte"       (boquilla, corte)
      "es para soldar"               (soldar)
      "1-101- de acetileno"          (1-101, acetileno)
      "para oxicorte"                (oxicorte)
      "victor original"              (victor)
    Examples that return False:
      "Aceites y Derivados"
      "Azucarera del Norte"
      "Constructora García S.A."
    """
    if not text:
        return False
    return bool(_TECH_CLARIF_RE.search(text))


def _extract_clarification_hint(text: str) -> str:
    """Pick the best Zoho-search suffix from a clarification message.
    Returns "" if nothing useful is found."""
    t = (text or "").lower()
    # Order matters — more specific first ("1-101-" before "corte").
    for kw, hint in _BOQUILLA_TYPE_HINTS.items():
        if kw in t:
            return hint
    return ""


def _parse_quote_name_response_open(text: str) -> str:
    """Parse customer's reply when we asked '¿A nombre de quién?' WITHOUT
    suggesting any name. Returns the resolved customer name.

    Robust to filler / connector phrases:
      - "sin nombre" / "consumidor" / similar → Consumidor Final
      - "Azucarera del Norte"                 → Azucarera del Norte
      - "es me la genera a nombre de Azucarera del Norte" → Azucarera del Norte
      - "para Enercom porfa"                  → Enercom
      - "hazla a nombre de Constructora García S.A." → Constructora García S.A.

    Strategy: fast paths for trivial cases (empty / "sí" / "sin nombre"), then
    take the literal if it looks like a clean name, otherwise fall back to a
    Haiku LLM extraction.

    v29 BUG FIX (jun-2026): Daniel reportó que cuando cliente escribe "A nombre
    de CESAR GARCIA" el PDF llegaba con "Facturar a: A nombre de CESAR GARCIA"
    (literal con el prefijo). Causa: el prefix-strip estaba ANIDADO dentro del
    'if len(tokens)<=6 and not has_filler', y el fallback del except devolvía
    el texto sin limpiar. Si el LLM call falla o devuelve el prefijo, el
    prefijo nunca se quitaba. Fix: extracción de prefijos al INICIO + final.
    """
    t = (text or "").strip().rstrip(".!?¡¿")
    if not t:
        return "Consumidor Final"

    # v29 FIX: normalizar whitespace (clientes a veces escriben "A  nombre de")
    # con doble espacio que rompía el match de prefix.
    t = re.sub(r"\s+", " ", t).strip()

    # v29 FIX: extracción de prefijos AL INICIO — antes del fast path 1, 2 y 3,
    # y AL FINAL del LLM/fallback path. Garantiza que nunca se devuelve un
    # prefijo "A nombre de" / "Para la empresa" / "Facturar a" en el output.
    def _strip_known_prefixes(s: str) -> str:
        """Strip 'a nombre de', 'para la empresa', etc., case-insensitive.
        Itera porque cliente puede escribir 'es para a nombre de X' con dos
        prefijos consecutivos."""
        prefixes = (
            "a nombre de ", "a nombre del ", "a nombre ",
            "para la empresa ", "para la compania ", "para la compañia ",
            "para la compañía ", "para mi empresa ", "para mi compañia ",
            "para mi compañía ", "para ", "para el ", "para la ",
            "facturar a ", "facturar para ", "facturar al ",
            "a la empresa ", "al cliente ", "al señor ", "a la señora ",
            "cotizar a ", "cotizar para ", "cotizar al ",
            "es para ", "es de ", "es a nombre de ",
            "mi nombre es ", "soy ", "represento a ",
            "hazla a nombre de ", "hagame la a nombre de ",
            "hagala a nombre de ", "ponela a nombre de ", "ponele ",
            "generame la a nombre de ", "generela a nombre de ",
        )
        s_clean = s.strip()
        # Iterar hasta que no haya más prefijos para quitar (max 5 iteraciones
        # para evitar loops si algo se vuelve recursivo).
        for _ in range(5):
            s_low = s_clean.lower()
            matched = False
            for prefix in prefixes:
                if s_low.startswith(prefix):
                    s_clean = s_clean[len(prefix):].strip()
                    matched = True
                    break
            if not matched:
                break
        return s_clean.strip(" \"\\\'.,;:")

    # Aplicar el strip al texto raw — esto cambia "A nombre de CESAR GARCIA"
    # a "CESAR GARCIA" antes de cualquier decisión.
    t_stripped = _strip_known_prefixes(t)
    if t_stripped and len(t_stripped.split()) >= 1 and not t_stripped.lower().startswith(("consumidor", "sin nombre")):
        # Si quedó algo razonable después de strip, usarlo como base
        t = t_stripped
    t_low = t.lower()

    # Fast path 1: explicit "yes" / generic affirm → no name given
    if t_low in _QUOTE_AFFIRM_WORDS or t_low in {"yes", "ok", "okay", "claro", "dale"}:
        return "Consumidor Final"

    # Fast path 2: explicit "sin nombre" / "consumidor"
    if (
        t_low in _QUOTE_NONAME_WORDS
        or t_low.startswith("consumidor")
        or t_low.startswith("sin nombre")
        or t_low == "sin"
        or t_low == "ninguno"
    ):
        return "Consumidor Final"

    # Fast path 3: clean short reply (≤6 tokens, no filler verbs) → take as-is
    tokens = t.split()
    has_filler = any(
        w in t_low for w in (
            "genera", "genere", "factur", "hago", "haga", "haz", "hace",
            "ponela", "ponele", "ponga", "se hace", "es para",
            "me la", "esta cot", "esa cot", "la cot",
        )
    )
    if len(tokens) <= 6 and not has_filler:
        # v29: redundante con strip inicial, pero defensive — aplicar de nuevo
        # por si quedaron prefijos no contemplados arriba.
        cleaned = _strip_known_prefixes(t)
        if cleaned:
            return cleaned[:80]

    # Slow path: Haiku LLM extraction for natural-language replies.
    try:
        msg = claude.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=80,
            system=(
                "Extraés el nombre del cliente o empresa de la respuesta del usuario "
                "a la pregunta '¿A nombre de quién genero la cotización?'. Devolvés "
                "EXCLUSIVAMENTE el nombre, sin frases, sin prefijos, sin signos de "
                "puntuación al final. Si el usuario dice variantes de 'sin nombre' / "
                "'consumidor final' / 'no importa', devolvés literalmente: Consumidor Final"
            ),
            messages=[{"role": "user", "content": [
                {"type": "text", "text": (
                    "Respuesta del usuario: \"" + text + "\"\n\n"
                    "Ejemplos:\n"
                    "  \"Azucarera del Norte\" → Azucarera del Norte\n"
                    "  \"es me la genera a nombre de Azucarera del Norte\" → Azucarera del Norte\n"
                    "  \"para Enercom porfa\" → Enercom\n"
                    "  \"hazla a nombre de Constructora García S.A.\" → Constructora García S.A.\n"
                    "  \"esta la genera a nombre de aceites y derivados\" → Aceites y Derivados\n"
                    "  \"sin nombre\" → Consumidor Final\n\n"
                    "Devolvé SOLO el nombre extraído (sin comillas, sin prefijos):"
                )}
            ]}],
        )
        extracted = msg.content[0].text.strip().strip("\"'.,;:")
        if not extracted:
            return "Consumidor Final"
        # v29 FIX: aplicar strip de prefijos al output del LLM por si devuelve
        # "A nombre de CESAR GARCIA" en vez de "CESAR GARCIA".
        extracted = _strip_known_prefixes(extracted)
        if not extracted:
            return "Consumidor Final"
        log_action("QuoteAgent", "name_extracted_via_llm", f"'{text[:60]}' → '{extracted[:60]}'")
        return extracted[:80]
    except Exception as e:
        log_action("QuoteAgent", "name_extract_error", str(e)[:200])
        # Fallback: last-resort literal cleanup.
        # v29 FIX: aplicar strip de prefijos también en fallback — antes
        # devolvía "A nombre de CESAR GARCIA" literal cuando LLM fallaba.
        fallback = _strip_known_prefixes(t).strip(" \"\\\'.,;:")[:80]
        return fallback or "Consumidor Final"


def _parse_quote_name_response(text: str, suggested: str) -> str:
    """Parse the customer's response to '¿A nombre de X o otra empresa?'.
    Returns resolved name. Defaults to 'Consumidor Final' on opt-out.
    """
    t = (text or "").lower().strip().rstrip(".!?¡¿")
    if not t:
        return suggested

    if t in _QUOTE_AFFIRM_WORDS:
        return suggested

    suggested_lower = (suggested or "").lower()
    if suggested_lower and t in (
        f"a nombre de {suggested_lower}",
        f"a nombre del {suggested_lower}",
        f"para {suggested_lower}",
        f"facturar a {suggested_lower}",
    ):
        return suggested

    if t in _QUOTE_NONAME_WORDS or t.startswith("consumidor"):
        return "Consumidor Final"

    for prefix in (
        "a nombre de ", "a nombre del ", "para ", "facturar a ",
        "a la empresa ", "cotizar a ", "facturar para ",
    ):
        if t.startswith(prefix):
            extracted = text[len(prefix):].strip().rstrip(".!?¡¿")
            return extracted or suggested

    if len(text.strip()) >= 2:
        return text.strip().rstrip(".!?¡¿")

    return suggested


# v31.7: cantidades explícitas en el texto — para el candado de cantidades
_QTY_UNIT_NUM_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(?:lbs?\b|libras?\b|unidades?\b|und\b|cajas?\b|"
    r"rollos?\b|kilos?\b|kg\b|quintal(?:es)?\b)", re.IGNORECASE)
_QTY_WORDS = {"una": 1, "un": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
              "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
              "doce": 12, "quince": 15, "veinte": 20, "veinticinco": 25,
              "treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60,
              "ochenta": 80, "cien": 100, "doscientos": 200, "doscientas": 200}


# v31.8: el extractor convierte unidades (20 KG → 44.09 LB, caja → 10/50 lb,
# rollos → lbs), así que la cantidad extraída puede ser un número EXPLÍCITO
# multiplicado por un factor legítimo. Aceptarlos para no preguntar de más
# (caso real 05-nov: '20 kg' del correo de Azunosa → 44.09 LB → el candado
# preguntaba la cantidad en loop infinito).
_QTY_ACCEPT_FACTORS = (2.20462, 2.0, 10.0, 11.0, 25.0, 33.0, 50.0)


def _qty_matches_explicit(rq: float, nums: set[float]) -> bool:
    for n in nums:
        if abs(rq - n) < 0.01:
            return True
        for f in _QTY_ACCEPT_FACTORS:
            if abs(rq - n * f) < 0.05:
                return True
        # v32.0 (bug): la división se aceptaba con TODOS los factores, así que
        # '10 libras' ÷ 10 = 1 dejaba pasar una cantidad de 1 cuando el texto
        # decía 10 (igual 50÷50, 33÷33, 25÷25, 11÷11, 2÷2). Solo LB→KG divide.
        if abs(rq - n / 2.20462) < 0.001:
            return True
    for a in nums:
        for b in nums:
            if abs(rq - a * b) < 0.01:
                return True
    return False


_PRESENTATION_WORDS_RE = re.compile(
    r"\b(cajas?|rollos?|carretes?|bolsas?|paquetes?|presentaci[oó]n)\b", re.IGNORECASE)
_MIG_HINT_RE = re.compile(
    r"\b(E71T|ER70S|ER\s?\d{3,4}|microalambre|fluxcore|flux\s*cored?|cobrizado|"
    r"mig|600\s*HT|chromium)\b", re.IGNORECASE)


def _fix_presentation_as_qty(req: dict, text: str) -> dict:
    """v32.0: '10 libras de 7018 de 1/8' → el extractor a veces devuelve
    product='electrodo 7018 1/8 10 LBS', quantity=1, unit='CAJA' (lo lee como
    UNA caja de 10 lbs) y la cotización salía con 1 libra. Si el texto dice
    'N libras' y NO habla de caja/rollo, la cantidad es N libras."""
    try:
        q = float(req.get("quantity", 1) or 1)
    except (TypeError, ValueError):
        return req
    unit = _normalize_unit(req.get("unit", "") or "")
    prod = req.get("product", "") or ""
    if q != 1 or unit not in ("CAJA", "LB", ""):
        return req
    if _PRESENTATION_WORDS_RE.search(text or "") or _MIG_HINT_RE.search(prod):
        return req
    m = _NAME_LBS_RE.search(prod)
    if not m:
        return req
    n = m.group(1)
    if not re.search(rf"(?<![\d.,/]){re.escape(n)}\s*(?:lbs?|libras?)\b", text or "",
                     re.IGNORECASE):
        return req
    fixed = dict(req)
    fixed["quantity"] = float(n)
    fixed["unit"] = "LB"
    fixed["product"] = re.sub(r"\s{2,}", " ", _NAME_LBS_RE.sub(" ", prod, count=1)).strip()
    log_action("QuoteAgent", "qty_from_presentation",
               f"'{prod[:50]}' 1 {unit or '?'} → {n} LB")
    return fixed


def _implicit_one_presentation(req: dict, nums: set[float]) -> bool:
    """Cantidad 1 implícita y legítima: 'rollo de E71T-GS de 10 lbs' o 'caja de
    50 lbs de 7018' sin decir cuántos — el número del texto es el PESO de la
    presentación (queda en el product como 'N LBS'), no la cantidad."""
    try:
        if float(req.get("quantity", 1) or 1) != 1:
            return False
    except (TypeError, ValueError):
        return False
    if _normalize_unit(req.get("unit", "") or "") not in ("ROLLO", "CAJA"):
        return False
    m = _NAME_LBS_RE.search(req.get("product", "") or "")
    return bool(m) and any(abs(float(m.group(1)) - n) < 0.01 for n in nums)


def _explicit_qty_numbers(text: str) -> set[float]:
    """Cantidades mencionadas en el texto. v31.9: CUALQUIER número suelto
    cuenta (antes exigía una unidad conocida pegada: '4 chaquetas', '5 sprays',
    'un spray' disparaban la pregunta en falso — 12 falsas alarmas en una
    semana). Se excluyen fracciones (1/8), diámetros (0.035) y números pegados
    a letras/guiones (E71T-1C, 308L-16, 2x4)."""
    t = _strip_accents((text or "").lower())
    t = re.sub(r"\d+\s*/\s*\d+", " ", t)          # fracciones
    t = re.sub(r"(?<!\d)0?\.\d{2,3}\b", " ", t)    # diámetros .035
    nums = {float(n.replace(",", "."))
            for n in re.findall(r"(?<![\w.\-])\d+(?:[.,]\d+)?(?![\w/\-])", t)}
    for w in re.findall(r"[a-z]+", t):
        if w in _QTY_WORDS:
            nums.add(float(_QTY_WORDS[w]))
    return nums


_NEW_QUOTE_RESET_RE = re.compile(
    r"\b(?:nueva\s+cotizaci[oó]n|cotizaci[oó]n\s+nueva|cotizame\s+de\s+nuevo)\b",
    re.IGNORECASE)


# v31.7: editar una estimación EXISTENTE por su número ('a la que termina en
# 7125 agregale...'). Carga la estimación como pending_confirmation y reusa
# todo el flujo de correcciones (agregar/cambiar/quitar). Solo trusted.
_EST_REF_RE = re.compile(
    r"(?:termina\s+(?:en|por)\s*0*(\d{3,6})\b|"
    r"(?:est(?:imaci[oó]n)?|cotizaci[oó]n)\s*(?:n[uú]mero|#|no\.?)?\s*[-: ]?\s*0*(\d{4,6})\b"
    r"(?!\s*(?:lbs?|libras?|und|unidades?|cajas?|rollos?|kilos?|kg|/)))",
    re.IGNORECASE)
_EST_EDIT_TRIGGER_RE = re.compile(
    r"\b(agrega|agregale|agregame|a[ñn]ade|a[ñn]adile|suma|sumale|mete|metele|"
    r"incluye|incluile|cambia|cambiale|corrige|corregile|quita|quitale|elimina)\w*\b",
    re.IGNORECASE)


def _fetch_estimate_by_tail(digits: str) -> dict | None:
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return None
    headers = {"Authorization": f"Zoho-oauthtoken {token}"}
    try:
        r = httpx.get("https://www.zohoapis.com/books/v3/estimates",
                      params={"organization_id": ZOHO_ORG_ID,
                              "estimate_number_contains": digits,
                              "per_page": 25, "sort_column": "date",
                              "sort_order": "D"},
                      headers=headers, timeout=12)
        ests = r.json().get("estimates", []) if r.status_code == 200 else []
    except Exception as e:
        log_action("ZohoAPI", "est_by_tail_error", str(e)[:120])
        ests = []
    if not ests:
        return None
    best = next((e for e in ests
                 if e.get("estimate_number", "").replace("-", "").endswith(digits)),
                ests[0])
    try:
        rd = httpx.get(
            f"https://www.zohoapis.com/books/v3/estimates/{best.get('estimate_id', '')}",
            params={"organization_id": ZOHO_ORG_ID}, headers=headers, timeout=12)
        return rd.json().get("estimate", {}) if rd.status_code == 200 else None
    except Exception as e:
        log_action("ZohoAPI", "est_detail_error", str(e)[:120])
        return None


def _try_estimate_edit_by_number(from_number: str, from_name: str, text: str,
                                 state: dict) -> bool:
    if not is_trusted_number(from_number) or not text:
        return False
    if not _EST_EDIT_TRIGGER_RE.search(text):
        return False
    m = _EST_REF_RE.search(text)
    if not m:
        return False
    digits = m.group(1) or m.group(2)
    est = _fetch_estimate_by_tail(digits)
    if not est:
        wa_send(from_number,
                f"No encontré ninguna estimación que termine en {digits}.")
        return True
    meta = get_conv_meta(state, from_number)
    from datetime import timedelta
    meta["pending_confirmation"] = {
        "estimate_id": est.get("estimate_id", ""),
        "estimate_number": est.get("estimate_number", ""),
        "customer_id": est.get("customer_id", ""),
        "line_items": [{"item_id": li.get("item_id", ""),
                        "name": li.get("name", ""),
                        "quantity": li.get("quantity", 0),
                        "rate": li.get("rate", 0),
                        "unit": li.get("unit", "")}
                       for li in est.get("line_items", [])],
        "total": float(est.get("total", 0) or 0),
        "expires_at": (datetime.now()
                       + timedelta(minutes=CONFIRMATION_TTL_MIN)).isoformat(),
        "awaiting_field_for_item": None,
        # v32.1: no reasignar una estimación ajena al editarla
        "salesperson_id": est.get("salesperson_id", "") or "",
    }
    save_state(state)
    log_action("QuoteAgent", "loaded_estimate_for_edit",
               f"{est.get('estimate_number')} tail={digits}")
    wa_send(from_number,
            f"Cargué la *{est.get('estimate_number')}* para editarla…")
    cleaned = _EST_REF_RE.sub(" ", text)
    cleaned = re.sub(r"\b(?:a\s+la|la|esa|esta)\s+(?:estimaci[oó]n|cotizaci[oó]n)\b",
                     " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip() or text
    confirmation_agent(from_number, from_name, cleaned, state)
    return True


# v31.9: TALLA como constraint duro (caso EST-007403: pidió chaqueta talla XL
# y el matcher puso TALLA-M). Nombres en catálogo: '... TALLA-M', '...ALLOY-L',
# '... TALLA XL'.
_TALLA_Q_RE = re.compile(r"\btalla\s*-?\s*(xxl|xl|l|m|s)\b", re.IGNORECASE)
_TALLA_NAME_RE = re.compile(r"(?:\bTALLA[\s-]*|-)(XXL|XL|L|M|S)\s*$", re.IGNORECASE)


def _enforce_talla(query: str, item: dict | None, catalog: list) -> dict | None:
    mq = _TALLA_Q_RE.search(query or "")
    if not mq or not item:
        return item
    want = mq.group(1).upper()
    name = (item.get("item_name") or item.get("name") or "").strip()
    mn = _TALLA_NAME_RE.search(name)
    if not mn or mn.group(1).upper() == want:
        return item
    base = _TALLA_NAME_RE.sub("", name).strip(" -").upper()
    for it in catalog or []:
        nm = (it.get("item_name") or it.get("name") or "").strip()
        m2 = _TALLA_NAME_RE.search(nm)
        if (m2 and m2.group(1).upper() == want
                and _TALLA_NAME_RE.sub("", nm).strip(" -").upper() == base):
            log_action("QuoteAgent", "talla_swap", f"{name[-12:]} → {nm[-12:]}")
            return it
    return item


def _state_is_fresh(st: dict, minutes: int = 30) -> bool:
    """True si un estado pendiente (pending_quote / pending_unit_q) fue
    creado hace menos de `minutes`. Sin fecha válida → viejo."""
    from datetime import timedelta
    try:
        return (datetime.fromisoformat((st or {}).get("asked_at", ""))
                >= datetime.now() - timedelta(minutes=minutes))
    except (ValueError, TypeError):
        return False


def _puq_merge_text(puq: dict, text: str) -> str | None:
    """v31.4: combina la respuesta a una pregunta de unidad/caja con el pedido
    original. Solo si la pregunta es fresca (≤30 min) y la respuesta es corta
    y no es una cotización nueva por sí misma."""
    req = (puq or {}).get("request_text", "")
    if not req:
        return None
    from datetime import timedelta
    try:
        fresh = (datetime.fromisoformat(puq.get("asked_at", ""))
                 >= datetime.now() - timedelta(minutes=30))
    except ValueError:
        fresh = False
    if not fresh:
        return None
    t = (text or "").strip()
    if not t or len(t) > 70 or re.search(r"cotiz", t, re.IGNORECASE):
        return None
    return f"{req} ({t})"


def quote_agent(from_number: str, from_name: str, text: str, state: dict):
    """Generate a Zoho estimate + PDF and send via WhatsApp.

    Two-phase flow when customer hasn't named the company in their message:
      Phase 1 — extract products, match Zoho, ASK "¿a nombre de X?".
      Phase 2 — when customer responds with name (or 'sí' / 'sin nombre'),
                orchestrator routes back here, we use stored items.
    """
    log_action("QuoteAgent", "start", f"{from_name}: {text[:80]}")
    history = state["conversations"].get(from_number, [])
    meta = get_conv_meta(state, from_number)
    pending = meta.get("pending_quote") or {}

    # v31.4: si el bot acababa de preguntar unidad/tamaño de caja, la
    # respuesta corta se COMBINA con el pedido original guardado, en vez de
    # depender del history (caso real 04-nov: '4 cajas de 6011 a nombre de
    # IMBA' → pregunta de unidad → 'si 40 libras' terminó identificando el
    # CHROME CARB de una consulta de la mañana).
    puq = meta.pop("pending_unit_q", None)
    puq_asks = 0
    if puq:
        save_state(state)
        merged = _puq_merge_text(puq, text)
        if merged:
            text = merged
            puq_asks = int(puq.get("asks", 0) or 0)
            log_action("QuoteAgent", "merged_unit_answer",
                       f"asks={puq_asks} {text[:80]}")

    if pending.get("items"):
        # Multi-message handling: if the user follows up with another quote
        # request ("y agregame 100 lbs de 6011 1/8"), DON'T treat that as the
        # customer name — merge the new items into pending_quote and re-ask
        # the name. Without this fix, "y agregame X 100 lbs" got interpreted
        # as a (failed) customer name → defaulted to Consumidor Final and the
        # second item was lost.
        # If the message contains a clear quantity+unit pattern (e.g.
        # "100 lbs de 6011 1/8") OR an explicit add-trigger ("agregame",
        # "tambien"), it's almost certainly an "add this too" rather than
        # a customer name. Use word-boundary regex so "aceites Y DErivados"
        # doesn't match "y de" as a substring.
        _ADD_TRIGGER_RE = re.compile(
            r"\b(agrega|agregame|agregue|también|tambien|ademas|además|"
            r"sumale|añadile|añade|y\s+(?:agregame|también|tambien|de|el|la|los|las))\b",
            re.IGNORECASE,
        )
        looks_like_more_items = (
            bool(_QTY_PRODUCT_RE.search(text or ""))
            or bool(_ADD_TRIGGER_RE.search(text or ""))
        )
        if looks_like_more_items:
            extra_items, _ = extract_items_for_quote(text, history)
            if extra_items:
                # Resolve catalog matches for the extra items, append to pending
                added_summary = []
                added_not_found = list(pending.get("not_found", []))
                added_unit_mm   = list(pending.get("unit_mismatches", []))
                for req in extra_items:
                    req = _fix_presentation_as_qty(req, text)
                    req_unit  = _normalize_unit(req.get("unit", ""))
                    zoho_item = zoho_search_item_for_quote(req["product"], requested_unit=req_unit)
                    if zoho_item and zoho_item.get("item_id"):
                        z_unit = _normalize_unit(zoho_item.get("unit", ""))
                        # v30.1: try unit conversion before rejecting
                        final_qty  = float(req.get("quantity", 1) or 1)
                        final_unit = z_unit
                        final_rate = float(zoho_item.get("rate", 0) or 0)
                        if req_unit and z_unit and req_unit != z_unit:
                            conv = _convert_units(
                                quantity=final_qty, requested_unit=req_unit,
                                catalog_unit=z_unit, catalog_rate=final_rate,
                                product_name=req["product"],
                                catalog_name=zoho_item.get("name", "") or "",
                            )
                            if conv is None:
                                added_unit_mm.append(req["product"])
                                continue
                            final_qty, final_rate, final_unit, _ = conv
                        pending["items"].append({
                            "item_id":  zoho_item["item_id"],
                            "name":     zoho_item.get("item_name", req["product"]),
                            "quantity": final_qty,
                            "rate":     final_rate,
                            "unit":     final_unit or "UND",
                        })
                        added_summary.append(
                            f"{final_qty:g} {final_unit or 'UND'} {zoho_item.get('item_name','')[:40]}"
                        )
                    else:
                        added_not_found.append(req["product"])
                pending["not_found"] = added_not_found
                pending["unit_mismatches"] = added_unit_mm
                meta["pending_quote"] = pending
                save_state(state)
                log_action(
                    "QuoteAgent", "merged_extra_items",
                    f"added={len(added_summary)} not_found={len(added_not_found)}",
                )
                items_summary = ", ".join((li.get("name", "") or "")[:30] for li in pending["items"])
                wa_send(
                    from_number,
                    "👍 Agregado a la cotización en proceso. Items actuales:\n"
                    + "\n".join(f"  • {li.get('quantity',1):g} {li.get('unit','UND')} {li.get('name','')[:50]}"
                                for li in pending["items"])
                    + "\n\n¿A nombre de quién o de qué empresa le genero la cotización? "
                    "(Si prefiere, escriba 'sin nombre' y la hago a nombre de Consumidor Final)",
                )
                return

        # v20: before treating the reply as a customer name, check whether it
        # looks more like a product clarification (e.g. "son boquillas de corte"
        # after we matched ambiguous "boquilla #N marca Victor"). If so, apply
        # the hint to re-resolve any ambiguous items in Zoho instead of saving
        # the message as the customer's name.
        if _looks_like_product_clarification(text):
            hint = _extract_clarification_hint(text)
            log_action(
                "QuoteAgent", "name_response_was_clarification",
                f"text='{text[:80]}' hint='{hint}'",
            )
            re_resolved = 0
            for li in pending["items"]:
                cur_name = (li.get("name") or "").lower()
                # We re-resolve ambiguous boquilla matches; safe to extend
                # later to other ambiguous categories.
                if "boquilla" in cur_name and hint:
                    # Try to keep size markers like "#1" / "VICTOR" by re-using
                    # the current Zoho name and appending the new hint.
                    new_query = f"{li.get('name','')} {hint}".strip()
                    matched = zoho_search_item_for_quote(
                        new_query, requested_unit=li.get("unit") or "",
                    )
                    if matched and matched.get("item_id") and matched["item_id"] != li.get("item_id"):
                        log_action(
                            "QuoteAgent", "boquilla_re_resolved",
                            f"'{li.get('name','')[:40]}' → '{matched.get('name','')[:40]}'",
                        )
                        li["item_id"] = matched["item_id"]
                        li["name"]    = matched.get("name") or li["name"]
                        li["rate"]    = matched.get("rate", li.get("rate"))
                        li["unit"]    = matched.get("unit") or li.get("unit")
                        re_resolved += 1
            meta["pending_quote"] = pending
            save_state(state)
            if re_resolved:
                summary_lines = "\n".join(
                    f"  • {li.get('quantity',1):g} {li.get('unit','UND')} {li.get('name','')[:50]}"
                    for li in pending["items"]
                )
                wa_send(
                    from_number,
                    f"👍 Anotado, aplico la aclaración. Items actualizados:\n{summary_lines}\n\n"
                    "¿A nombre de quién o de qué empresa le genero la cotización? "
                    "(Si prefiere, escriba 'sin nombre' y la hago a nombre de Consumidor Final)",
                )
            else:
                wa_send(
                    from_number,
                    "👍 Anotado. Para esa cotización, ¿a nombre de quién o de qué empresa? "
                    "(Si prefiere, escriba 'sin nombre' y la hago a nombre de Consumidor Final)",
                )
            return

        # Open name parsing — no "suggested" fallback.
        customer_name = _parse_quote_name_response_open(text)
        # v24: anti-impersonation. If the requesting phone is not authorized
        # for the customer they're trying to quote 'a nombre de', downgrade
        # to Consumidor Final and tell them.
        customer_name, _downgraded, _antiimp_msg = _authorize_pricebook(from_number, customer_name)
        if _antiimp_msg:
            wa_send(from_number, _antiimp_msg)
        line_items = pending["items"]
        not_found = pending.get("not_found", [])
        unit_mismatches = pending.get("unit_mismatches", [])
        meta.pop("pending_quote", None)
        log_action("QuoteAgent", "resumed_pending",
                   f"name='{customer_name}' items={len(line_items)} downgraded={_downgraded}")
    else:
        items_requested, company_name_override = extract_items_for_quote(text, history)

        if not items_requested:
            wa_send(
                from_number,
                "¡Con gusto le preparo la cotización! 📋\n\n"
                "Por favor indíqueme qué productos necesita y en qué cantidades. "
                "Ejemplo: *10 cajas de electrodo 6010 1/8* o *5 caretas básicas*.",
            )
            return

        line_items = []
        not_found = []
        unit_mismatches = []
        needs_price = []         # v29.3: items que matchearon pero tienen rate=0 en Zoho
        fraction_mismatches = [] # v29.3: items donde el matching ignoró la fracción
        soft_alternatives = []   # v29.6: items no encontrados con presentación exacta pero existen variantes
        caja_questions = []      # v30.4: "caja" de electrodo sin tamaño — preguntar 10 o 50 lbs, no adivinar
        qty_questions = []       # v31.7: cantidad extraída que no aparece en el texto → preguntar
        _explicit_nums = _explicit_qty_numbers(text)
        for req in items_requested:
            # v31.7: candado de cantidades. Caso real 04-nov (EST-007119, nota
            # de voz revuelta): pidió 44+150+22 lbs y la cotización salió con
            # 84 LB de un solo item. Si la cantidad extraída no está explícita
            # en el texto (ni como producto a×b, ej. 2 rollos × 33), PREGUNTAR
            # en vez de cotizar mal o defaultear 1 lb en silencio.
            # v32.0: 'N libras de X' leído como 1 caja de N lbs → N libras.
            req = _fix_presentation_as_qty(req, text)
            _rq = float(req.get("quantity", 1) or 1)
            # v31.8: acepta conversiones legítimas (KG×2.20462, cajas, rollos).
            # v31.9: se pregunta UNA sola vez; la respuesta del usuario manda.
            if (not _qty_matches_explicit(_rq, _explicit_nums)
                    and not _implicit_one_presentation(req, _explicit_nums)
                    and puq_asks < 1):
                qty_questions.append((req["product"], _rq))
                continue
            req_unit = _normalize_unit(req.get("unit", ""))
            zoho_item = zoho_search_item_for_quote(req["product"], requested_unit=req_unit)
            zoho_item = _enforce_talla(req["product"], zoho_item, fetch_zoho_catalog())
            # v29.6: si el unit pedido es ROLLO/LB y no salió match, reintentar
            # SIN filtro de unidad — el catálogo es inconsistente (mismo MIG
            # cobrizado catalogado como ROLLO en un variant y LB en otro).
            if (not zoho_item or not zoho_item.get("item_id")) and req_unit in ("LB", "ROLLO"):
                zoho_item = zoho_search_item_for_quote(req["product"], requested_unit="")
                if zoho_item and zoho_item.get("item_id"):
                    log_action("QuoteAgent", "retry_no_unit_filter",
                               f"req_unit={req_unit} matched='{zoho_item.get('name','')[:60]}'")
            if zoho_item and zoho_item.get("item_id"):
                matched_unit = _normalize_unit(zoho_item.get("unit", ""))

                # v30.1 BUG FIX (jun-2026, caso Azunosa EST-005237): cliente
                # pidió 200/150/20 KG de electrodos, bot rechazaba con
                # "unit_mismatch" porque catálogo en LB. PERO Zoho tiene
                # conversión global LB↔KG↔MT (2.20462) y CAJA→LB por peso.
                # En vez de rechazar: convertir cantidad+rate y cotizar en
                # la unidad pedida por el cliente.
                final_qty  = max(1.0, float(req.get("quantity", 1)))
                final_unit = matched_unit
                final_rate = float(zoho_item.get("rate") or 0)
                conversion_note = ""

                # v30.4: cliente pidió "caja" de electrodo SIN decir el tamaño
                # → preguntar (10 o 50 lbs), no adivinar con el default por
                # alloy. Regla de Daniel: "si yo le digo caja, que me pregunte
                # caja de 10 o de 50".
                if (req_unit == "CAJA" and matched_unit == "LB"
                        and not re.search(r"\b\d+(?:\.\d+)?\s*(?:lbs?|libras?)\b",
                                          req["product"], re.IGNORECASE)):
                    caja_questions.append(req["product"])
                    log_action("QuoteAgent", "caja_sin_tamano", req["product"][:60])
                    continue

                if req_unit and matched_unit and req_unit != matched_unit:
                    conv = _convert_units(
                        quantity       = final_qty,
                        requested_unit = req_unit,
                        catalog_unit   = matched_unit,
                        catalog_rate   = final_rate,
                        product_name   = req["product"],
                        catalog_name   = zoho_item.get("name", "") or "",
                    )
                    if conv is None:
                        # No hay conversión válida (ej. CAJA→LB para tiza)
                        unit_mismatches.append(
                            f"{req['product']} (pidió {req_unit}, en catálogo solo hay {matched_unit})"
                        )
                        continue
                    final_qty, final_rate, final_unit, conversion_note = conv
                    log_action("QuoteAgent", "unit_converted",
                               f"{req['product'][:40]}: {req.get('quantity',1)} {req_unit} → "
                               f"{final_qty:g} {final_unit} @ L{final_rate:.4f} ({conversion_note})")

                # v29.3 BUG FIX (jun-2026): Daniel reportó cotización EST-005149
                # donde cliente pidió ER4043 TIG 1/16 y el bot matcheó al
                # ER4043 3/32 (con precio L310) en lugar de avisar que el 1/16
                # no existe. Verificar que la FRACCIÓN del query aparece en el
                # nombre del item — si pidió 1/16 y el matched name tiene 3/32
                # o 1/8 explícitamente, ese match es FALSO.
                req_fracs = set(re.findall(r"\b\d+/\d+\b", req["product"]))
                cand_fracs = set(re.findall(r"\b\d+/\d+\b", zoho_item.get("name", "") or ""))
                if req_fracs and cand_fracs and not (req_fracs & cand_fracs):
                    fraction_mismatches.append(
                        f"{req['product']} (pidió fracción {','.join(req_fracs)}, en catálogo solo {','.join(cand_fracs)})"
                    )
                    continue

                # v30.4 (caso EST-007072, nov-2026): igual que la fracción,
                # el PESO de presentación es constraint duro. Cliente pidió
                # rollo de 2 LBS y el matcher entregó el de 10 LBS. Si query
                # e item especifican peso y NO coinciden → alternativas
                # (preguntar), nunca sustituir en silencio.
                req_w  = _extract_weights(req["product"])
                cand_w = _extract_weights(zoho_item.get("name", "") or "")
                if req_w and cand_w and not (req_w & cand_w):
                    alternatives = _find_alternative_presentations(req["product"])
                    if alternatives:
                        soft_alternatives.append({"req": req, "options": alternatives})
                    else:
                        fraction_mismatches.append(
                            f"{req['product']} (pidió {','.join(sorted(req_w))} lbs, "
                            f"en catálogo el item es de {','.join(sorted(cand_w))} lbs)"
                        )
                    log_action("QuoteAgent", "weight_mismatch_blocked",
                               f"req='{req['product'][:40]}' cand='{(zoho_item.get('name') or '')[:40]}'")
                    continue

                # v29.3 BUG FIX: Daniel reportó ER316L 1/16 cotizado a L0.00 —
                # el item existía en Zoho pero el campo rate estaba vacío.
                # Estos items NO deben entrar en el PDF formal — el cliente
                # recibe cotización con totales bajos/inválidos. Excluir y
                # marcar como "precio por confirmar".
                if final_rate <= 0:
                    needs_price.append({
                        **zoho_item,
                        "quantity": max(1, int(req.get("quantity", 1))),
                        "requested_product": req["product"],
                    })
                    log_action("QuoteAgent", "skipped_zero_rate",
                               f"sku={zoho_item.get('sku','?')} name={zoho_item.get('name','')[:50]}")
                    continue

                # v30.1: usar quantity/rate/unit POST-conversión (no los raw
                # del zoho_item) para que el PDF muestre KG cuando cliente pidió KG.
                line_items.append({
                    **zoho_item,
                    "quantity": final_qty,
                    "rate":     final_rate,
                    "unit":     final_unit,
                    "conversion_note": conversion_note,
                })
            else:
                # v29.6: antes de declarar "no encontrado", intentar soft-match
                # de presentaciones — si el cliente pidió 10 lbs y solo existe en
                # 11 lbs, sugerir las alternativas en lugar de cortar la venta.
                alternatives = _find_alternative_presentations(req["product"])
                if alternatives:
                    soft_alternatives.append({
                        "req": req,
                        "options": alternatives,
                    })
                else:
                    not_found.append(req["product"])

        # v31.7: cantidades sin confirmar — preguntar ANTES de cotizar nada
        if qty_questions:
            qlines = []
            for p, q in qty_questions[:6]:
                if q == 1:
                    qlines.append(f"• *{p[:60]}* — ¿qué cantidad?")
                else:
                    qlines.append(f"• *{p[:60]}* — ¿qué cantidad? (entendí {q:g})")
            for p in caja_questions[:4]:
                qlines.append(f"• *{p[:60]}* — ¿caja de 10 o de 50 lbs?")
            wa_send(from_number,
                    "Para no equivocarme, confirmame cantidades:\n" + "\n".join(qlines))
            meta["pending_unit_q"] = {"request_text": text,
                                      "asked_at": datetime.now().isoformat(),
                                      "asks": puq_asks + 1}
            save_state(state)
            log_action("QuoteAgent", "asked_quantities",
                       f"{len(qty_questions)} items (+{len(caja_questions)} cajas) "
                       f"asks={puq_asks + 1}")
            return

        # v30.4: cajas sin tamaño — preguntar antes de cotizar
        if caja_questions and not line_items:
            if len(caja_questions) == 1:
                q_msg = (f"¿La caja de *{caja_questions[0]}* la necesita "
                         f"de 10 lbs o de 50 lbs?")
            else:
                q_msg = ("Para estas cajas, ¿me confirma el tamaño "
                         "(10 lbs o 50 lbs)?\n• " + "\n• ".join(caja_questions))
            wa_send(from_number, q_msg)
            meta["pending_unit_q"] = {"request_text": text,
                                      "asked_at": datetime.now().isoformat()}
            save_state(state)
            log_action("QuoteAgent", "asked_caja_size", f"{len(caja_questions)} items")
            return

        if unit_mismatches and not line_items:
            # v31.4: a números internos no les decimos "comuníquese al
            # 3334-0477" — ese número ES Daniel.
            _tail = ("" if is_trusted_number(from_number)
                     else f" O si prefiere, comuníquese al {ELECTRODE_REDIRECT_PHONE}.")
            wa_send(
                from_number,
                "Necesito confirmar la unidad de medida antes de cotizar:\n\n"
                f"• {chr(10).join(unit_mismatches)}\n\n"
                "¿Me confirma si es por libra, por unidad o por caja?" + _tail,
            )
            meta["pending_unit_q"] = {"request_text": text,
                                      "asked_at": datetime.now().isoformat()}
            save_state(state)
            return

        # v29.3: si NO hay line_items con precio válido pero SÍ hay items en
        # needs_price o fraction_mismatches, avisarlos explícitamente al cliente
        # en lugar del mensaje genérico "no pude ubicar".
        # v29.6: ANTES de mostrar "no encontrado", si hay soft_alternatives,
        # ofrecer las presentaciones disponibles al cliente — no cortar la venta.
        if not line_items:
            # v29.6: priorizar soft-match — mostrar alternativas ANTES del mensaje
            # genérico "no encontrado" / "no puedo generar".
            if soft_alternatives:
                msg_parts = ["No tengo la presentación exacta que pidió, pero sí manejo estas:\n"]
                for alt in soft_alternatives:
                    req = alt["req"]
                    opts = alt["options"]
                    msg_parts.append(f"\n*Para {req['product']}:*")
                    for o in opts[:5]:
                        rate_with_isv = round(float(o.get("rate", 0)) * 1.15, 2)
                        unit_label = o.get("unit") or "UND"
                        msg_parts.append(
                            f"  • {o['item_name']} — *{rate_with_isv:,.2f} lempiras {_unit_words(unit_label)}* (con ISV)"
                        )
                msg_parts.append(
                    "\n\n¿Le sirve alguna? Confírmeme cuál y la cantidad para "
                    "preparar la cotización formal."
                )
                wa_send(from_number, "\n".join(msg_parts))
                log_action("QuoteAgent", "soft_match_offered",
                           f"alternatives={sum(len(a['options']) for a in soft_alternatives)} "
                           f"reqs={len(soft_alternatives)}")
                return

            problems = []
            if needs_price:
                names = ", ".join((n.get("name") or n.get("requested_product",""))[:50] for n in needs_price)
                problems.append(f"Sin precio cargado: {names}")
            if fraction_mismatches:
                problems.append("Medidas no disponibles:\n  • " + "\n  • ".join(fraction_mismatches))
            if not_found:
                problems.append("No encontrados: " + ", ".join(not_found))
            if problems:
                wa_send(
                    from_number,
                    "No puedo generar la cotización automática por estos puntos:\n\n"
                    + "\n\n".join(problems)
                    + f"\n\nPara cotización manual, comuníquese al {ELECTRODE_REDIRECT_PHONE}. 📋",
                )
                return
            product_list = ", ".join(r["product"] for r in items_requested)
            wa_send(
                from_number,
                f"Identifiqué que necesita: *{product_list}*.\n\n"
                "Sin embargo, no pude ubicar ese(os) producto(s) en nuestro sistema para generar la cotización automática. "
                f"Por favor comuníquese al {ELECTRODE_REDIRECT_PHONE} para que le preparemos la cotización manualmente. "
                "Podemos enviarla por WhatsApp o correo electrónico. 📋",
            )
            return

        # v29.3: si HAY line_items válidos pero algunos quedaron en needs_price
        # o fraction_mismatches, generar el PDF de los que SÍ tienen precio y
        # avisar al cliente que los otros requieren cotización manual.
        # v29.6: también surface las soft_alternatives aquí como "para los otros
        # ítems no tengo la presentación exacta pero manejo estas".
        if needs_price or fraction_mismatches or soft_alternatives or caja_questions:
            warning_lines = []
            if caja_questions:
                warning_lines.append("⚠️ Confírmeme el tamaño de caja (10 o 50 lbs) para: "
                                     + ", ".join(caja_questions))
            if needs_price:
                names = ", ".join((n.get("name") or n.get("requested_product",""))[:50] for n in needs_price)
                warning_lines.append(f"⚠️ Sin precio cargado: {names}")
            if fraction_mismatches:
                warning_lines.append("⚠️ Medidas no disponibles:")
                for fm in fraction_mismatches:
                    warning_lines.append(f"   • {fm}")
            if soft_alternatives:
                warning_lines.append("⚠️ Presentación exacta no disponible — alternativas:")
                for alt in soft_alternatives:
                    req = alt["req"]
                    warning_lines.append(f"   • Para {req['product']}:")
                    for o in alt["options"][:3]:
                        rate_with_isv = round(float(o.get("rate", 0)) * 1.15, 2)
                        unit_label = o.get("unit") or "UND"
                        warning_lines.append(
                            f"      - {o['item_name']} ({rate_with_isv:,.2f} lempiras {_unit_words(unit_label)})"
                        )
            warning_text = "\n".join(warning_lines)
            # Guardar el warning en pending_quote para incluirlo cuando se mande la cotización final
            # (lo usamos en submit_pending_quote_to_console / al final del flow)
            # Por ahora: notificar antes de avanzar.
            log_action("QuoteAgent", "partial_quote_with_warnings",
                       f"valid={len(line_items)} skipped={len(needs_price)+len(fraction_mismatches)} "
                       f"soft={len(soft_alternatives)}")

        # Trusted users (vendedores SUMIN reenviando solicitudes de clientes
        # finales) cotizan para clientes distintos en cada conversación. NO
        # podemos asumir el nombre del quote anterior — el LLM extractor a veces
        # lee el history y devuelve "enercom" para el siguiente quote, aunque sea
        # para otra empresa. Para trusted: SIEMPRE preguntar nombre, ignorar el
        # override automático.
        if is_trusted_number(from_number):
            # v31.4: si el MENSAJE ACTUAL dice explícitamente "a nombre de X",
            # usarlo — no re-preguntar. El skip del override era por nombres
            # viejos que el extractor pescaba del history; un "a nombre de"
            # escrito en este mensaje no es eso.
            _m_name = (re.search(r"\b(?:a|en)\s+nombre\s+de\s+(?!qui[eé]n)([^\n,;?(.]{3,60})",
                                 text, re.IGNORECASE)
                       or re.search(r"\bnombre\s+(?!de\b)([A-ZÁÉÍÓÚÑ][^\n,;?(.]{2,60})",
                                    text))
            if _m_name:
                company_name_override = _m_name.group(1).strip(" .")
                override_active = True
                log_action("QuoteAgent", "trusted_explicit_name", company_name_override)
            else:
                override_active = False
                log_action("QuoteAgent", "trusted_skip_override",
                           f"trusted user — asking for name regardless of override='{company_name_override}'")
        else:
            override_active = bool(company_name_override and len(company_name_override) > 1)

        if override_active:
            customer_name = company_name_override
            # v24: anti-impersonation also for the override path (cliente
            # menciona 'cotizar a nombre de Aceydesa' en el primer mensaje).
            customer_name, _downgraded, _antiimp_msg = _authorize_pricebook(from_number, customer_name)
            if _antiimp_msg:
                wa_send(from_number, _antiimp_msg)
        else:
            # IMPORTANT: do NOT suggest the WhatsApp profile name. Many customers
            # use nicknames, emojis or informal handles in their WhatsApp profile
            # ("DP", "el diablito", etc.) — that should NEVER end up on a formal
            # quote. We ask openly and default to Consumidor Final on opt-out.
            meta["pending_quote"] = {
                "items": line_items,
                "not_found": not_found,
                "unit_mismatches": unit_mismatches,
                "asked_at": datetime.now().isoformat(),
            }
            save_state(state)
            items_summary = ", ".join((li.get("name", "") or "")[:35] for li in line_items)
            wa_send(
                from_number,
                f"¡Con gusto le preparo la cotización! 📋\n\n"
                f"Identifiqué: *{items_summary}*\n\n"
                f"¿A nombre de quién o de qué empresa le genero la cotización? "
                f"(Si prefiere, escriba 'sin nombre' y la hago a nombre de Consumidor Final)"
            )
            log_action("QuoteAgent", "asked_customer_name_open", "")
            return

    # v30.5: pedido que venía "con envío a X" → agregar línea FLETE DE
    # MERCADERIA con la tarifa Expreco y el peso estimado del pedido.
    fctx = meta.get("flete_ctx") or {}
    if fctx:
        from datetime import timedelta
        fresh = False
        try:
            fresh = datetime.fromisoformat(fctx.get("at", "")) >= datetime.now() - timedelta(minutes=45)
        except ValueError:
            pass
        frow = _expreco_rate_for(fctx.get("origen", ""), fctx.get("destino", "")) if fresh else None
        if frow:
            peso = _estimate_order_weight_lbs(line_items)
            fcalc = calcular_flete(frow, peso if peso > 0 else None)
            fitem = _find_flete_zoho_item() if fcalc["total"] is not None else None
            if fitem and fcalc["total"] is not None:
                line_items.append({
                    "item_id": fitem["item_id"],
                    "name": fitem.get("item_name", "FLETE DE MERCADERIA"),
                    "quantity": 1, "rate": round(float(fcalc["total"]), 2),
                    "unit": fitem.get("unit", ""),
                })
                log_action("QuoteAgent", "flete_added_to_quote",
                           f"{fctx['destino']} peso={peso} lbs L{fcalc['total']}")
        meta.pop("flete_ctx", None)
        save_state(state)

    estimate = zoho_create_estimate(customer_name, from_number, line_items)
    if not estimate:
        wa_send(
            from_number,
            "Hubo un problema generando la cotización en nuestro sistema. "
            f"Por favor contáctenos al {ELECTRODE_REDIRECT_PHONE}.",
        )
        return

    est_number = estimate.get("estimate_number", "—")
    est_id     = estimate.get("estimate_id", "")
    total      = estimate.get("total", 0.0)

    # ─── APPROVAL MODE ─────────────────────────────────────────────────
    # If approval mode is on, register the quote in the console (status =
    # pending_approval) and send the customer a holding message. The vendor
    # approves from /approvals, which triggers the formal quote send.
    #
    # Exception: trusted internal SUMIN numbers (founders, store tablets, key
    # employees) skip the gate and fall through to direct-send below.
    if QUOTE_APPROVAL_MODE and not is_trusted_number(from_number):
        notes_for_console = f"Cotización Zoho EST {est_number} — a nombre de {customer_name}"
        if not_found:
            notes_for_console += f". Items no encontrados: {', '.join(not_found)}"
        if unit_mismatches:
            notes_for_console += f". Mismatches de unidad: {', '.join(unit_mismatches)}"
        ok = submit_pending_quote_to_console(
            phone=from_number,
            customer_name=customer_name,
            line_items=line_items,
            zoho_estimate_id=est_id,
            estimate_number=est_number,
            notes=notes_for_console,
        )
        items_summary = ", ".join(li.get("name", "")[:30] for li in line_items[:3])
        more = f" (+{len(line_items) - 3} más)" if len(line_items) > 3 else ""
        if ok:
            wa_send(
                from_number,
                f"Buen día! Estamos preparando su cotización formal "
                f"({items_summary}{more}). En breve un miembro de nuestro "
                f"equipo se la enviará por este mismo medio. Gracias por su "
                f"paciencia 🙏",
            )
            log_action("QuoteAgent", "submitted_for_approval",
                       f"est={est_number} total=L{total:,.2f} → {customer_name}")
        else:
            # Console down — fall back to direct send so the customer is not stuck.
            log_action("QuoteAgent", "approval_submit_failed_fallback_direct", est_number)
            lines_txt = "\n".join(
                f"  • {li['quantity']:g} x {li['name']} — {li['rate'] * li['quantity'] * 1.15:,.2f} lempiras (con ISV)"
                for li in line_items
            )
            wa_send(
                from_number,
                f"✅ *Cotización #{est_number}*\n"
                f"A nombre de: {customer_name}\n\n"
                f"{lines_txt}\n\n"
                f"*Total (ISV incluido):* L{total:,.2f}",
            )
        # Skip PDF send + history append below — done.
        meta["last_active"] = datetime.now().isoformat()
        meta["last_msg"] = text[:80]
        history.append({"role": "user", "content": text})
        history.append({"role": "assistant",
                        "content": f"[Cotización #{est_number} pendiente de aprobación humana, total: L{total:,.2f}]"})
        state["conversations"][from_number] = history[-20:]
        save_state(state)
        return

    # ─── DIRECT MODE (legacy, only when QUOTE_APPROVAL_MODE=off) ────────
    lines_txt = "\n".join(
        f"  • {li['quantity']:g} x {li['name']} — {li['rate'] * li['quantity'] * 1.15:,.2f} lempiras (con ISV)"
        for li in line_items
    )
    summary = (
        f"✅ *Cotización #{est_number}*\n"
        f"A nombre de: {customer_name}\n\n"
        f"{lines_txt}\n\n"
        f"*Total (ISV incluido):* L{total:,.2f}\n\n"
        f"📄 Enviando el PDF ahora..."
    )
    if not_found:
        summary += f"\n\n⚠️ No encontramos en catálogo: {', '.join(not_found)}. Contáctenos para agregarlos."
    if unit_mismatches:
        summary += ("\n\n⚠️ No cotizamos por diferencia de unidad: "
                    f"{', '.join(unit_mismatches)}. "
                    f"Confírmenos la unidad correcta o comuníquese al {ELECTRODE_REDIRECT_PHONE}.")
    wa_send(from_number, summary)

    pdf_bytes = zoho_get_estimate_pdf(est_id)
    if pdf_bytes:
        wa_send_document(from_number, pdf_bytes,
                         f"Cotizacion_SUMIN_{est_number}.pdf",
                         f"Cotización #{est_number} — SUMIN")
    else:
        wa_send(from_number,
                f"(No se pudo generar el PDF automáticamente. "
                f"Su cotización #{est_number} está registrada en nuestro sistema.)")

    # Post-confirmación: snapshot del quote y prompt al usuario para validar/corregir
    # antes de cerrar. Si algo está mal (cantidades mal leídas en OCR, producto
    # incorrecto), corrige acá y el bot actualiza Zoho + manda PDF nuevo.
    zoho_customer_id = estimate.get("customer_id", "") if isinstance(estimate, dict) else ""
    if zoho_customer_id:
        _save_pending_confirmation(
            meta,
            estimate_id=est_id,
            estimate_number=est_number,
            customer_id=zoho_customer_id,
            customer_name=customer_name,
            line_items=line_items,
            total=total,
        )
        _send_confirmation_prompt(from_number, line_items, total, est_number)

    if from_name and from_name != from_number:
        meta["name"] = from_name
    meta["last_active"] = datetime.now().isoformat()
    meta["last_msg"] = text[:80]
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant",
                    "content": f"[Cotización #{est_number} generada para {customer_name}. Total: L{total:,.2f}]"})
    state["conversations"][from_number] = history[-20:]
    save_state(state)
    log_action("QuoteAgent", "done",
               f"Estimate #{est_number} → {customer_name} total=L{total:,.2f}")


# ════════════════════════════════════════════════════════════════════════════════
# ─── ORCHESTRATOR ────────────────────────────────────────────────────────────
# ════════════════════════════════════════════════════════════════════════════════

_MIG_HANDOFF_REPLY_RE = re.compile(r"^\s*([1-6])\s*[:\.\)\-]?\s*(.*)$", re.DOTALL)


def _try_consume_mig_handoff(from_number: str, text: str, state: dict) -> bool:
    """If `text` is a numbered MIG handoff reply from Daniel and there is a
    pending handoff for him, dispatch the appropriate vague message to the
    waiting customer and consume the handoff. Returns True if consumed."""
    if from_number != DANIEL_PHONE:
        return False
    m = _MIG_HANDOFF_REPLY_RE.match(text or "")
    if not m:
        return False
    number = m.group(1)
    extra = (m.group(2) or "").strip()
    system_name = MIG_SYSTEM_BY_NUMBER.get(number)
    if not system_name:
        return False
    d_meta = get_conv_meta(state, DANIEL_PHONE)
    handoffs = d_meta.get("mig_handoffs", []) or []
    # Drop expired handoffs first.
    now = datetime.now()
    fresh = []
    for h in handoffs:
        try:
            if datetime.fromisoformat(h.get("expires_at", "")) > now:
                fresh.append(h)
        except Exception:
            pass
    if not fresh:
        d_meta["mig_handoffs"] = []
        save_state(state)
        return False
    # FIFO: oldest pending handoff is the one Daniel is replying to. (If the
    # mapping ever feels wrong he can ping again with a fresh photo.)
    target = fresh.pop(0)
    d_meta["mig_handoffs"] = fresh
    customer = target["customer_phone"]
    customer_name = target.get("customer_name", "") or ""
    first_name = customer_name.split()[0] if customer_name else "estimado cliente"

    msg_to_customer = (
        f"¡Hola {first_name}! 👋 Identificamos su consumible: corresponde al "
        f"sistema MIG **{system_name}**. Manejamos boquilla, tobera y difusor "
        f"para esa línea."
    )
    if extra:
        msg_to_customer += f"\n\n{extra}"
    msg_to_customer += "\n\n¿Le confirmo precio y disponibilidad? (cantidad y modo de retiro)"

    try:
        wa_send(customer, msg_to_customer)
        wa_send(
            DANIEL_PHONE,
            f"✅ Mandé al cliente {customer_name or '(sin nombre)'} ({customer}) "
            f"que su sistema es {system_name}. "
            + (f"Le adjunté tu nota: «{extra[:100]}»" if extra else "")
            + (f"\n\nPendientes restantes: {len(fresh)}" if fresh else ""),
        )
        # v23: mark the customer's conv as "MIG attended" so the next message
        # ("sí porfa de boquilla, difusor y tobera") doesn't trigger the
        # generic 'pedir foto del difusor' rule and create a loop.
        from datetime import timedelta
        c_meta = get_conv_meta(state, customer)
        c_meta["mig_attended"] = {
            "system_name": system_name,
            "until": (datetime.now() + timedelta(hours=24)).isoformat(),
        }
        save_state(state)
        log_action("MIGHandoff", "consumed", f"customer={customer} system={system_name}")
        return True
    except Exception as e:
        log_action("MIGHandoff", "send_error", str(e)[:200])
        # Restore the handoff so Daniel can retry.
        d_meta["mig_handoffs"] = [target] + fresh
        save_state(state)
        return False


# ─── FLETE EXPRECO (v30.3) ───────────────────────────────────────────────────
# Tarifario de Expreco en data/expreco_rates.json (generado del Excel CXCPRECIOS
# que manda Expreco). Tipo 1: valor_base cubre peso_base_lbs y cada libra extra
# cuesta valor_exceso_lb. Tipo 3: valor_fijo (tarifa plana). Montos ANTES de ISV.
# Origen default: SAN PEDRO SULA; TEGUCIGALPA solo si el mensaje lo dice
# explícitamente como salida ("desde Tegucigalpa", "el de Tegucigalpa").
# Encomienda default: CAJA.

_EXPRECO_RATES: list | None = None
_FLETE_STOPWORDS = {"LA", "EL", "DE", "DEL", "LOS", "LAS", "SAN", "STA", "SANTA", "ALDEA"}
_FLETE_KEYWORD_RE = re.compile(
    r"\b(env[ií]os?|env[ií]a[nr]?|flete|enviar|mandar|mandan|encomienda)\b", re.IGNORECASE)
_FLETE_WEIGHT_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(libras?|lbs?|lb|kilos?|kilogramos?|kgs?|kg)\b", re.IGNORECASE)
_FLETE_ORIGEN_TGU_RE = re.compile(
    r"\b(desde|salida\s+de?|saliendo\s+de|sale\s+de)\s+(tegucigalpa|tgu|teguz)\b"
    r"|\bel\s+de\s+tegucigalpa\b", re.IGNORECASE)
_ADD_FLETE_RE = re.compile(
    r"\bagreg\w*\b[^\n]*\bflete\b|\bflete\b[^\n]*\bagreg\w*\b"
    r"|\bsum[aá]\w*\b[^\n]*\bflete\b|\bmet[eé]\w*\b[^\n]*\bflete\b", re.IGNORECASE)


def _flete_norm(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^A-Z0-9]+", " ", s.upper()).strip()


def _load_expreco_rates() -> list:
    global _EXPRECO_RATES
    if _EXPRECO_RATES is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "data", "expreco_rates.json")
        try:
            with open(path, encoding="utf-8") as f:
                _EXPRECO_RATES = json.load(f)
        except Exception as e:
            log_action("Flete", "rates_load_error", str(e))
            _EXPRECO_RATES = []
    return _EXPRECO_RATES


_HN_DEPTOS = {"EL PARAISO", "CORTES", "YORO", "COLON", "COPAN", "CHOLUTECA",
              "COMAYAGUA", "LA PAZ", "SANTA BARBARA", "OCOTEPEQUE", "INTIBUCA",
              "VALLE", "ATLANTIDA", "LEMPIRA", "OLANCHO", "FRANCISCO MORAZAN",
              "GRACIAS A DIOS", "ISLAS DE LA BAHIA"}


def _expreco_match_destino(text: str, origen: str):
    """Devuelve (fila única | None, candidatos ambiguos). Solo filas CAJA."""
    tnorm = " " + _flete_norm(text) + " "
    ttokens = set(tnorm.split())
    best, best_key = [], (0.0, 0)
    full_hits = []
    for r in _load_expreco_rates():
        if r["origen"] != origen or r["encomienda"] != "CAJA":
            continue
        dn = _flete_norm(r["destino"])
        _pos = tnorm.find(f" {dn} ")
        if _pos >= 0:
            full_hits.append((_pos, dn, r))
        dtokens = [t for t in dn.split() if t]
        matched = [t for t in dtokens if t in ttokens]
        # exigir al menos un token "fuerte" (no stopword) presente
        if not any(t not in _FLETE_STOPWORDS and len(t) >= 3 for t in matched):
            continue
        score = len(matched) / len(dtokens)
        if f" {dn} " in tnorm:
            score = 1.0 + len(dn) / 100.0  # substring completo gana; más largo mejor
        if score < 0.6:
            continue
        key = (score, len(dn))
        if key > best_key:
            best_key, best = key, [r]
        elif key == best_key:
            best.append(r)
    # v32.4: 'Danlí, El Paraíso' / 'Tocoa, Colón' = ciudad + departamento. Si
    # el texto nombra completo un destino y DESPUÉS un departamento que también
    # es destino del tarifario, gana la ciudad (antes ganaba el nombre más largo).
    if full_hits:
        full_hits.sort(key=lambda h: h[0])
        first_pos, first_dn, first_row = full_hits[0]
        later = [h for h in full_hits[1:] if h[0] >= first_pos + len(first_dn)]
        if (first_dn not in _HN_DEPTOS and later
                and all(h[1] in _HN_DEPTOS for h in later)
                and len(later) == len(full_hits) - 1):
            return first_row, []
    if len(best) == 1:
        return best[0], []
    if len(best) > 1:
        return None, [b["destino"].title() for b in best[:4]]
    return None, []


def _detect_flete_query(text: str) -> dict | None:
    """Detecta pregunta de flete: keyword de envío + destino del tarifario."""
    if not text or not _FLETE_KEYWORD_RE.search(text):
        return None
    origen = "TEGUCIGALPA" if _FLETE_ORIGEN_TGU_RE.search(text) else "SAN PEDRO SULA"
    row, candidates = _expreco_match_destino(text, origen)
    if row is None and not candidates:
        return None
    peso = None
    peso_original = ""
    m = _FLETE_WEIGHT_RE.search(text)
    if m:
        peso = float(m.group(1).replace(",", "."))
        if m.group(2).lower().startswith(("k",)):
            peso_original = f"{m.group(1)} kg"
            peso = round(peso * 2.20462, 1)
    return {"row": row, "candidates": candidates, "peso_lbs": peso,
            "peso_original": peso_original, "origen": origen}


def _unit_words(unit: str) -> str:
    """v30.6: unidad en palabras para el formato de precios de Daniel."""
    return {"UND": "cada uno", "LB": "cada libra", "ROLLO": "cada rollo",
            "CAJA": "cada caja", "KG": "cada kilo"}.get(
        _normalize_unit(unit or ""), "cada uno")


def calcular_flete(row: dict, peso_lbs: float | None, peso_original: str = "") -> dict:
    """Arma el cálculo y el mensaje. total=None cuando falta el peso (tipo 1)."""
    header = f"🚚 Flete Expreco {row['origen'].title()} → {row['destino'].title()} (caja)"
    if row["tipo"] == 3:
        total = row["valor_fijo"]
        return {"total": total,
                "mensaje": f"{header}\nTarifa fija: *{total:,.2f} lempiras* (antes de ISV)"}
    base, pb, exc = row["valor_base"], row["peso_base_lbs"], row["valor_exceso_lb"]
    if peso_lbs is None:
        return {"total": None,
                "mensaje": (f"{header}\nBase (hasta {pb:g} lbs): {base:,.2f} lempiras + "
                            f"{exc:,.2f} lempiras por libra adicional.\n"
                            f"¿Cuántas libras pesa el envío?")}
    extra_lbs = max(0.0, peso_lbs - pb)
    total = round(base + extra_lbs * exc, 2)
    peso_txt = f"{peso_original} ≈ {peso_lbs:g} lbs" if peso_original else f"{peso_lbs:g} lbs"
    lines = [header, f"Peso: {peso_txt}", f"Base (hasta {pb:g} lbs): {base:,.2f} lempiras"]
    if extra_lbs > 0:
        lines.append(f"Exceso: {extra_lbs:g} lbs × {exc:,.2f} = {extra_lbs * exc:,.2f} lempiras")
    lines.append(f"*Total: {total:,.2f} lempiras* (antes de ISV)")
    return {"total": total, "mensaje": "\n".join(lines)}


def _find_flete_zoho_item() -> dict | None:
    """Item de VENTA del flete. v32.0 (bug): antes devolvía el PRIMER item con
    'FLETE' en el nombre, y por orden alfabético ese es 'FLETE CIF PROVEEDOR'
    (item de COMPRA, no vendible) — la línea de flete nunca quedaba bien en la
    cotización. Ahora: 'FLETE DE MERCADERIA' exacto; si no, uno vendible."""
    fletes = [it for it in fetch_zoho_catalog()
              if "FLETE" in (it.get("item_name") or "").upper()]
    for it in fletes:
        if (it.get("item_name") or "").strip().upper() == "FLETE DE MERCADERIA":
            return it
    for it in fletes:
        if "MERCADER" in (it.get("item_name") or "").upper():
            return it
    for it in fletes:
        if it.get("can_be_sold") is True or it.get("item_type") == "sales":
            return it
    return None


def _expreco_rate_for(origen: str, destino: str) -> dict | None:
    """Lookup directo de la fila CAJA por origen+destino exactos."""
    for r in _load_expreco_rates():
        if r["origen"] == origen and r["destino"] == destino and r["encomienda"] == "CAJA":
            return r
    return None


def _estimate_order_weight_lbs(line_items: list) -> float:
    """v30.5: peso estimado del pedido para calcular el flete.
    LB → qty directo; KG → ×2.20462; peso en el nombre (rollos/cajas) →
    qty × peso; CAJA sin peso en nombre → default por alloy; UND sin peso
    (accesorios) → 0 (no pesan para la tarifa base)."""
    total = 0.0
    for li in line_items:
        unit = _normalize_unit(li.get("unit", ""))
        qty  = float(li.get("quantity") or 0)
        name = li.get("name", "") or ""
        m = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:lbs?|libras?)\b", name, re.IGNORECASE)
        if unit == "LB":
            total += qty
        elif unit == "KG":
            total += qty * 2.20462
        elif m:
            total += qty * float(m.group(1))
        elif unit == "CAJA":
            bw = _detect_box_weight_lb(name)
            if bw:
                total += qty * bw
    return round(total, 1)


def flete_agent(from_number: str, text: str, state: dict) -> bool:
    """Responde preguntas de flete Expreco de forma determinística (sin LLM).
    Corre ANTES de los flows pendientes para que una pregunta de envío no sea
    tragada por la captura de nombre de cliente. Devuelve True si respondió."""
    q = _detect_flete_query(text)
    if not q:
        return False
    meta = get_conv_meta(state, from_number)

    # v30.5 (bug 02-nov): mensaje con ITEMS a cotizar + "con envío a X" — NO
    # interceptar (el flete se tragaba la cotización entera y tomaba el peso
    # de la caja como peso del envío). Guardar contexto y dejar que el quote
    # flow agregue la línea FLETE DE MERCADERIA con el peso real del pedido.
    # La detección de cotización se evalúa SIN la parte del flete (keyword,
    # destino y su peso), para que "que vale el envío a X 10 libras" solo
    # no cuente como cotización.
    _residual = _FLETE_KEYWORD_RE.sub(" ", text or "")
    _residual = _FLETE_WEIGHT_RE.sub(" ", _residual, count=1)
    _residual = _flete_norm(_residual)
    if q["row"] is not None:
        for _tok in _flete_norm(q["row"]["destino"]).split():
            _residual = re.sub(rf"\b{re.escape(_tok)}\b", " ", _residual)
    if detect_quote_request(_residual.lower()):
        if q["row"] is not None:
            meta["flete_ctx"] = {"origen": q["row"]["origen"],
                                 "destino": q["row"]["destino"],
                                 "at": datetime.now().isoformat()}
            save_state(state)
            log_action("Flete", "ctx_stashed_for_quote", q["row"]["destino"])
        return False
    if q["row"] is None:
        wa_send(from_number,
                "Para el flete encontré varios destinos posibles: "
                + ", ".join(q["candidates"]) + ". ¿Cuál es?")
        log_action("Flete", "ambiguous", ", ".join(q["candidates"]))
        return True
    calc = calcular_flete(q["row"], q["peso_lbs"], q["peso_original"])
    msg = calc["mensaje"]
    pc = meta.get("pending_confirmation")
    if calc["total"] is not None:
        meta["last_flete"] = {
            "destino": q["row"]["destino"], "origen": q["row"]["origen"],
            "total": calc["total"], "at": datetime.now().isoformat(),
        }
        if pc and not _confirmation_expired(pc):
            msg += (f"\n\nSi querés lo agrego a la cotización "
                    f"#{pc['estimate_number']}: respondé *agregar flete*.")
    wa_send(from_number, msg)
    log_action("Flete", "answered",
               f"{q['row']['origen']}→{q['row']['destino']} peso={q['peso_lbs']} total={calc['total']}")
    if from_number not in state["conversations"]:
        state["conversations"][from_number] = []
    history = state["conversations"][from_number]
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": msg})
    state["conversations"][from_number] = history[-20:]
    save_state(state)
    return True


def _try_add_flete_to_pending(from_number: str, text: str, state: dict) -> bool:
    """'agregar flete' → mete el último flete calculado como línea FLETE DE
    MERCADERIA en la cotización pendiente de confirmación y regenera el PDF."""
    if not text or not _ADD_FLETE_RE.search(text):
        return False
    meta = get_conv_meta(state, from_number)
    lf = meta.get("last_flete") or {}
    pc = meta.get("pending_confirmation")
    if not lf or not pc or _confirmation_expired(pc):
        return False
    from datetime import timedelta
    try:
        if datetime.fromisoformat(lf.get("at", "")) < datetime.now() - timedelta(minutes=60):
            return False
    except ValueError:
        return False
    item = _find_flete_zoho_item()
    if not item:
        wa_send(from_number,
                "No encontré el item FLETE DE MERCADERIA en Zoho Books — "
                "agregalo manualmente a la cotización por favor.")
        return True
    pc["line_items"].append({
        "item_id": item["item_id"],
        "name": item.get("item_name", "FLETE DE MERCADERIA"),
        "quantity": 1, "rate": round(float(lf["total"]), 2),
        "unit": item.get("unit", ""),
    })
    wa_send(from_number,
            f"Agregando flete Expreco a {lf['destino'].title()} "
            f"(L{lf['total']:,.2f} antes de ISV) y regenerando PDF...")
    log_action("Flete", "added_to_quote", f"est={pc.get('estimate_number')} L{lf['total']}")
    _push_corrections_to_zoho_and_resend(from_number, pc, meta, state)
    return True


# ─── AGENTE INTERNO TOOL-USE (v31.0 — solo números de Daniel) ───────────────
# Fase 2 del plan: un agente con herramientas reales reemplaza a sales_agent
# SOLO para los números de Daniel. Los clientes siguen con el pipeline v30.x.
# El agente puede componer consultas (ventas por cliente/período, comparar
# meses, costos, flete, catálogo) llamando tools y viendo los datos reales.

DANIEL_PHONE_2 = "50433340477"   # segundo número de Daniel (habla con el bot)
INTERNAL_AGENT_NUMBERS = set(AUTHORIZED_NUMBERS)   # v32.5: los 6 autorizados

_INV_CACHE: dict = {"details": {}}

# v31.1: alias de clientes como los dice Daniel → nombre real en Zoho.
# Agregar acá los que vaya dando ("hay varios así, se los vamos dando poco a poco").
CLIENT_ALIASES: dict[str, str] = {
    "azunosa": "AZUCARERA DEL NORTE",
    "chumbagua": "AZUCARERA CHUMBAGUA",   # compra bajo 2 nombres (+ ENERGIA CHUMBAGUA)
}


def _tool_costo_item(args: dict) -> dict:
    producto = args.get("producto", "") or ""
    catalog = fetch_zoho_catalog()
    item = match_product_to_catalog(producto, catalog) if catalog else None
    if not item:
        cands = [it.get("item_name") for it in
                 _prefilter_catalog(_normalize_query_for_search(producto), catalog, top_n=5)]
        return {"error": "sin match único", "candidatos": cands}
    hist = _item_purchase_history(item.get("item_id", ""),
                                  vendor_name=item.get("vendor_name", "") or "")
    po = []
    if not hist:
        po = _item_po_history(item.get("item_id", ""))
        vid = po[0].get("vendor_id", "") if po else ""
        if vid:
            hist = _item_purchase_history(item.get("item_id", ""), vendor_id=vid)
    wac, st, asset = _item_cost_summary(item.get("item_id", ""))
    return {"item": item.get("item_name"), "entradas_factura": hist,
            "ordenes_compra": po if not hist else [],
            "costo_promedio_libros_L": wac, "activo_L": asset, "stock": st,
            "venta_base_L": float(item.get("rate") or 0)}


def _tool_tabla_proveedor(args: dict) -> dict:
    vid, vname = _match_vendor_in_text(args.get("proveedor", "") or "")
    if not vid:
        return {"error": "proveedor no encontrado en Zoho"}
    toks = {t.rstrip("S") for t in _flete_norm(args.get("filtro", "") or "").split()
            if len(t) >= 5}
    return {"proveedor": vname, "tabla": _vendor_cost_table(vid, toks)}


def _tool_flete(args: dict) -> dict:
    origen = "TEGUCIGALPA" if "teguc" in (args.get("origen", "") or "").lower() \
        else "SAN PEDRO SULA"
    row, cands = _expreco_match_destino(args.get("destino", "") or "", origen)
    if row is None:
        return {"error": "destino no encontrado en tarifario", "candidatos": cands}
    peso = args.get("peso_lbs")
    calc = calcular_flete(row, float(peso) if peso else None)
    return {"detalle": calc["mensaje"], "total_L_antes_isv": calc["total"]}


def _tool_listar_clientes(args: dict) -> dict:
    token = get_zoho_access_token()
    if not token:
        return {"error": "sin token Zoho"}
    buscar = (args.get("buscar", "") or "").strip()
    alias = CLIENT_ALIASES.get(_strip_accents(buscar).lower())
    if alias:
        args = {**args, "buscar": alias}
    try:
        r = httpx.get("https://www.zohoapis.com/books/v3/contacts",
                      params={"organization_id": ZOHO_ORG_ID,
                              "contact_type": "customer",
                              "contact_name_contains": (args.get("buscar", "") or "")[:50],
                              "per_page": 15},
                      headers={"Authorization": f"Zoho-oauthtoken {token}"}, timeout=12)
        cs = r.json().get("contacts", []) if r.status_code == 200 else []
    except Exception as e:
        return {"error": str(e)[:120]}
    return {"clientes": [{"contact_id": c.get("contact_id"),
                          "nombre": c.get("contact_name")} for c in cs]}


def _tool_ventas_item(args: dict) -> dict:
    """Ventas (facturas de cliente) de un producto en un rango de fechas,
    opcionalmente filtrado por cliente. SOLO LECTURA."""
    token = get_zoho_access_token()
    if not token:
        return {"error": "sin token Zoho"}
    headers = {"Authorization": f"Zoho-oauthtoken {token}"}
    producto = args.get("producto", "") or ""
    catalog = fetch_zoho_catalog()
    q = _normalize_query_for_search(producto)
    strong = [t for t in _query_tokens(q) if len(t) >= 4][:3]
    targets = {}
    for it in _prefilter_catalog(q, catalog, top_n=15):
        nm = _strip_accents(it.get("item_name", "")).lower()
        if strong and not all(t in nm for t in strong):
            continue
        targets[it.get("item_id")] = it
    if not targets:
        for it in _prefilter_catalog(q, catalog, top_n=3):
            targets[it.get("item_id")] = it
    if not targets:
        return {"error": "producto no encontrado en catálogo"}

    params = {"organization_id": ZOHO_ORG_ID, "per_page": 200}
    if args.get("desde"):
        params["date_start"] = args["desde"]
    if args.get("hasta"):
        params["date_end"] = args["hasta"]
    if args.get("cliente_id"):
        params["customer_id"] = args["cliente_id"]
    invoices, page = [], 1
    while page <= 3:
        params["page"] = page
        try:
            r = httpx.get("https://www.zohoapis.com/books/v3/invoices",
                          params=params, headers=headers, timeout=15)
            data = r.json() if r.status_code == 200 else {}
        except Exception as e:
            return {"error": str(e)[:120]}
        invoices.extend(data.get("invoices", []))
        if not data.get("page_context", {}).get("has_more_page"):
            break
        page += 1

    qty_by_unit: dict = {}
    monto = 0.0
    n_match = 0
    fetched_new = 0
    truncado = False
    for inv in invoices:
        iid = inv.get("invoice_id", "")
        det = _INV_CACHE["details"].get(iid)
        if det is None:
            if fetched_new >= 120:
                truncado = True
                break
            fetched_new += 1
            try:
                rd = httpx.get(f"https://www.zohoapis.com/books/v3/invoices/{iid}",
                               params={"organization_id": ZOHO_ORG_ID},
                               headers=headers, timeout=10)
                det = _slim_zoho_doc(rd.json().get("invoice", {}), "invoice") if rd.status_code == 200 else {}
            except Exception:
                det = {}
            _cache_put(_INV_CACHE["details"], iid, det, 1500)
        hit = False
        for li in det.get("line_items", []):
            if li.get("item_id") in targets:
                unit = _normalize_unit(li.get("unit", "")) or "UND"
                qty_by_unit[unit] = qty_by_unit.get(unit, 0.0) + float(li.get("quantity") or 0)
                monto += float(li.get("item_total") or 0)
                hit = True
        if hit:
            n_match += 1
    return {"items_considerados": [it.get("item_name") for it in targets.values()][:8],
            "cantidad_por_unidad": qty_by_unit,
            "monto_total_L_sin_isv": round(monto, 2),
            "facturas_con_el_item": n_match,
            "facturas_revisadas": len(invoices),
            "resultado_parcial": truncado,
            "nota": "montos de factura sin ISV; cantidades en la unidad de cada línea"}


# ─── v32.0: el agente interno también COTIZA ────────────────────────────────
# Antes, en los números de Daniel las cotizaciones seguían pasando por el
# pipeline viejo (extractor Haiku + regex), que es donde se perdían cantidades
# ("10 libras" → 1), se caían las correcciones por nota de voz y no entraba el
# flete. Ahora el cerebro grande entiende el pedido completo (con el contexto
# de la conversación) y llama crear_cotizacion con items, cantidades, cliente
# y destino de envío explícitos. Apagable con AGENT_QUOTES=off en Render.
AGENT_QUOTES_ENABLED = os.environ.get("AGENT_QUOTES", "on").lower() in {"on", "1", "true", "yes"}


def _agent_item_row(it: dict) -> dict:
    rate = float(it.get("rate") or 0)
    return {"item_id": it.get("item_id"), "nombre": it.get("item_name") or it.get("name"),
            "sku": it.get("sku"), "unidad": it.get("unit"),
            "precio_base": rate, "precio_con_isv": round(rate * 1.15, 2),
            "stock": it.get("stock_on_hand"),
            "proveedor": it.get("vendor_name", "")}


def _tool_buscar_items(args: dict) -> dict:
    catalog = fetch_zoho_catalog()
    raw = args.get("query", "") or ""
    q = _normalize_query_for_search(raw)
    out = [_agent_item_row(it) for it in _prefilter_catalog(q, catalog, top_n=12)
           if it.get("can_be_sold") is not False]
    res = {"items": out}
    # 'sugerido' = el matcher afinado del catálogo (reglas de marca, fracción,
    # peso de presentación). El agente lo verifica contra lo pedido.
    try:
        m = match_product_to_catalog(
            raw, catalog, requested_unit=_normalize_unit(args.get("unidad", "") or ""))
        if isinstance(m, dict) and m.get("item_id"):
            res["sugerido"] = _agent_item_row(m)
    except Exception as e:
        log_action("Agent", "sugerido_error", str(e)[:120])
    return res


def _agent_build_line(it: dict, by_id: dict) -> tuple[dict | None, str]:
    """Convierte un item pedido por el agente en una línea de cotización.
    Devuelve (linea, error)."""
    cat = by_id.get(str(it.get("item_id") or ""))
    if not cat:
        return None, (f"item_id '{it.get('item_id')}' no existe en el catálogo — "
                      "usá el item_id EXACTO que devuelve buscar_items")
    name = cat.get("item_name", "") or ""
    try:
        qty = float(it.get("cantidad") or 0)
    except (TypeError, ValueError):
        qty = 0.0
    if qty <= 0:
        return None, f"{name}: cantidad inválida ({it.get('cantidad')!r})"
    cat_unit = _normalize_unit(cat.get("unit", "") or "")
    rate = float(cat.get("rate") or 0)
    req_unit = _normalize_unit(it.get("unidad") or "") or cat_unit
    unit = cat_unit
    m_w = _NAME_LBS_RE.search(name)
    if req_unit == cat_unit:
        pass
    elif req_unit in ("ROLLO", "UND") and cat_unit not in ("LB", "KG"):
        pass   # se vende por pieza/rollo: la cantidad es el conteo
    elif req_unit == "ROLLO" and cat_unit == "LB":
        if not m_w:
            return None, (f"{name}: se vende por libra y el nombre no trae el peso "
                          "del rollo — pasá la cantidad en LB")
        qty = qty * float(m_w.group(1))       # zoho_create_estimate lo muestra en ROLLO
    elif req_unit == "LB" and cat_unit not in ("LB", "KG") and m_w:
        k = qty / float(m_w.group(1))
        if abs(k - round(k)) > 1e-6 or round(k) < 1:
            return None, (f"{name}: viene en presentación de {m_w.group(1)} lbs; "
                          f"{qty:g} lbs no es un número entero de unidades")
        qty = float(round(k))
    else:
        conv = _convert_units(quantity=qty, requested_unit=req_unit,
                              catalog_unit=cat_unit, catalog_rate=rate,
                              product_name=name)
        if conv is None:
            return None, (f"{name}: no se puede cotizar en {req_unit} "
                          f"(en catálogo se vende por {cat_unit or 'UND'})")
        qty, rate, unit, _ = conv
    if rate <= 0:
        return None, f"{name}: no tiene precio cargado en Zoho"
    return {"item_id": cat.get("item_id"), "name": name, "quantity": qty,
            "rate": rate, "unit": unit or "UND"}, ""


def _tool_crear_cotizacion(args: dict, ctx: dict) -> dict:
    from_number = ctx.get("from_number", "")
    state = ctx.get("state")
    if ctx.get("quote_sent"):
        return {"error": f"ya se creó {ctx.get('quote_number', 'la cotización')} en este "
                         "turno — no la dupliques"}
    cliente = (args.get("cliente") or "").strip()
    if not cliente:
        return {"error": "falta el cliente: preguntale a Daniel a nombre de quién "
                         "(o usá 'Consumidor Final' si dijo sin nombre)"}
    items_in = args.get("items") or []
    if not isinstance(items_in, list) or not items_in:
        return {"error": "no hay items"}
    by_id = {str(it.get("item_id")): it for it in fetch_zoho_catalog()}
    line_items, errores = [], []
    for it in items_in:
        line, err = _agent_build_line(it if isinstance(it, dict) else {}, by_id)
        if line:
            line_items.append(line)
        else:
            errores.append(err)
    if errores:
        return {"error": "NO se creó la cotización — corregí esto y volvé a llamar",
                "detalles": errores}

    # Flete: línea FLETE DE MERCADERIA con tarifa Expreco y peso del pedido
    flete_info = None
    dest = (args.get("flete_destino") or "").strip()
    if dest:
        origen = ("TEGUCIGALPA" if "teguc" in (args.get("flete_origen") or "").lower()
                  else "SAN PEDRO SULA")
        row, cands = _expreco_match_destino(dest, origen)
        if row is None:
            return {"error": "NO se creó la cotización: destino de flete no encontrado "
                             "o ambiguo en el tarifario Expreco",
                    "candidatos": cands,
                    "nota": "preguntale a Daniel cuál destino es (o si la quiere sin flete)"}
        peso = args.get("flete_peso_lbs")
        try:
            peso = float(peso) if peso else _estimate_order_weight_lbs(line_items)
        except (TypeError, ValueError):
            peso = _estimate_order_weight_lbs(line_items)
        fcalc = calcular_flete(row, peso if peso and peso > 0 else None)
        if fcalc["total"] is None:
            return {"error": "NO se creó la cotización: para el flete hace falta el peso "
                             "del envío (el pedido no trae peso) — preguntá las libras y "
                             "pasalas en flete_peso_lbs"}
        fitem = _find_flete_zoho_item()
        if not fitem:
            return {"error": "NO se creó la cotización: no encuentro el item "
                             "'FLETE DE MERCADERIA' en Zoho"}
        line_items.append({"item_id": fitem.get("item_id"),
                           "name": fitem.get("item_name", "FLETE DE MERCADERIA"),
                           "quantity": 1, "rate": round(float(fcalc["total"]), 2),
                           "unit": fitem.get("unit", "") or "UND"})
        flete_info = {"destino": row["destino"], "origen": row["origen"],
                      "peso_lbs": peso, "monto_sin_isv": round(float(fcalc["total"]), 2)}
        log_action("Agent", "flete_added_to_quote",
                   f"{row['destino']} peso={peso} L{fcalc['total']}")

    customer_name, _down, _msg = _authorize_pricebook(from_number, cliente)
    estimate = zoho_create_estimate(customer_name, from_number, line_items)
    if not estimate:
        return {"error": "Zoho rechazó la cotización (no se creó). Revisá cliente e items."}
    est_number = estimate.get("estimate_number", "—")
    est_id = estimate.get("estimate_id", "")
    total = float(estimate.get("total", 0.0) or 0.0)
    ctx["quote_sent"] = True
    ctx["quote_number"] = est_number

    lines_txt = "\n".join(
        f"  • {li['quantity']:g} {li.get('unit') or 'UND'} · {li['name']} — "
        f"{li['rate'] * li['quantity'] * 1.15:,.2f} lempiras (con ISV)"
        for li in line_items)
    wa_send(from_number,
            f"✅ *Cotización #{est_number}*\nA nombre de: {customer_name}\n\n"
            f"{lines_txt}\n\n*Total (ISV incluido):* L{total:,.2f}\n\n"
            f"📄 Enviando el PDF ahora...")
    pdf_bytes = zoho_get_estimate_pdf(est_id)
    if pdf_bytes:
        wa_send_document(from_number, pdf_bytes, f"Cotizacion_SUMIN_{est_number}.pdf",
                         f"Cotización #{est_number} — SUMIN")
    else:
        wa_send(from_number, f"(No se pudo generar el PDF automáticamente. La cotización "
                             f"#{est_number} está registrada en Zoho.)")
    if state is not None:
        meta = get_conv_meta(state, from_number)
        for _k in ("pending_quote", "pending_unit_q", "flete_ctx"):
            meta.pop(_k, None)
        zoho_customer_id = estimate.get("customer_id", "")
        if zoho_customer_id:
            _save_pending_confirmation(
                meta, estimate_id=est_id, estimate_number=est_number,
                customer_id=zoho_customer_id, customer_name=customer_name,
                line_items=line_items, total=total)
            _send_confirmation_prompt(from_number, line_items, total, est_number)
        # v32.4: referencia de la última cotización del chat (para cambiarle
        # el cliente sin duplicarla, aunque ya haya vencido la confirmación).
        meta["agent_last_quote"] = {
            "estimate_id": est_id, "estimate_number": est_number,
            "customer_id": zoho_customer_id, "customer_name": customer_name,
            "line_items": [dict(li) for li in line_items], "total": total,
            "at": datetime.now().isoformat()}
        save_state(state)
    resumen = "; ".join(f"{li['quantity']:g} {li.get('unit') or 'UND'} {li['name']}"
                        for li in line_items)
    ctx.setdefault("notes", []).append(
        f"[Cotización #{est_number} creada para {customer_name}: {resumen}. "
        f"Total L{total:,.2f}]")
    log_action("Agent", "quote_created",
               f"{est_number} → {customer_name} total=L{total:,.2f} items={len(line_items)}")
    return {"ok": True, "estimate_number": est_number, "cliente": customer_name,
            "total_con_isv": total, "lineas": resumen, "flete": flete_info,
            "nota": "Ya se le envió a Daniel el resumen, el PDF y el menú de revisión. "
                    "Respondé con UNA línea corta, sin repetir el detalle."}


def _tool_cambiar_cliente_cotizacion(args: dict, ctx: dict) -> dict:
    """v32.4: cambia el cliente de la ÚLTIMA cotización creada en este chat
    (misma estimación en Zoho) en vez de crear una duplicada."""
    from_number = ctx.get("from_number", "")
    state = ctx.get("state")
    if state is None:
        return {"error": "sin estado de conversación"}
    cliente = (args.get("cliente") or "").strip()
    if not cliente:
        return {"error": "falta el nombre del cliente nuevo"}
    meta = get_conv_meta(state, from_number)
    pc = meta.get("pending_confirmation")
    if pc and _confirmation_expired(pc):
        pc = None
    target = pc or _agent_last_quote(meta)
    if not target or not target.get("estimate_id"):
        return {"error": "no hay una cotización reciente de este chat para cambiar. "
                         "Si Daniel da el número ('la que termina en 7125'), que lo diga así."}
    ref = re.sub(r"\D", "", str(args.get("estimate_number") or ""))
    num = str(target.get("estimate_number") or "")
    if ref and not re.sub(r"\D", "", num).endswith(ref.lstrip("0") or ref):
        return {"error": f"solo puedo cambiar la última cotización de este chat ({num}). "
                         "Para otra, que Daniel diga 'a la que termina en NNNN…'."}
    customer_name, _down, _msg = _authorize_pricebook(from_number, cliente)
    if _is_test_mode():
        customer_id = "TEST-CUSTOMER"
    else:
        customer_id = zoho_get_or_create_customer(customer_name, from_number)
    if not customer_id:
        return {"error": f"no pude ubicar ni crear el cliente '{customer_name}' en Zoho"}
    if "salesperson_id" in target:
        sp_id = target.get("salesperson_id") or ""
    else:
        sp_id = (_salesperson_for(from_number) or ("", ""))[0]
    upd = zoho_update_estimate(target["estimate_id"], customer_id,
                               target.get("line_items", []), salesperson_id=sp_id)
    if not upd:
        return {"error": "Zoho no aceptó el cambio de cliente (la cotización quedó como estaba)"}
    total = float(upd.get("total", target.get("total", 0)) or 0)
    for q in (pc, meta.get("agent_last_quote")):
        if q and q.get("estimate_id") == target["estimate_id"]:
            q["customer_id"] = customer_id
            q["customer_name"] = customer_name
            q["total"] = total
    wa_send(from_number, f"✅ *Cotización #{num}* ahora a nombre de: {customer_name}\n"
                         f"*Total (ISV incluido):* L{total:,.2f}\n\n📄 Enviando el PDF ahora...")
    pdf_bytes = zoho_get_estimate_pdf(target["estimate_id"])
    if pdf_bytes:
        wa_send_document(from_number, pdf_bytes, f"Cotizacion_SUMIN_{num}.pdf",
                         f"Cotización #{num} — SUMIN")
    save_state(state)
    ctx["quote_changed"] = True
    ctx.setdefault("notes", []).append(
        f"[Cotización #{num}: cliente cambiado a {customer_name}. Total L{total:,.2f}]")
    log_action("Agent", "quote_customer_changed", f"{num} → {customer_name}")
    return {"ok": True, "estimate_number": num, "cliente": customer_name,
            "total_con_isv": total,
            "nota": "Ya se le envió a Daniel el aviso y el PDF nuevo. Respondé UNA línea corta."}


_AGENT_TOOL_DEFS = [
    {"name": "buscar_items",
     "description": "Busca productos en el catálogo de Zoho. Devuelve hasta 12 candidatos (item_id, nombre, unidad de venta, precio base y con ISV, stock) y, si lo hay, 'sugerido': el match del catálogo afinado. Llamala una vez por producto.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Producto con aleación, diámetro y presentación, ej. 'electrodo 7018 1/8', 'microalambre ER70S-6 0.035 33 lbs'"},
         "unidad": {"type": "string", "description": "Opcional: LB, UND, ROLLO o KG si Daniel la dijo"}},
         "required": ["query"]}},
    {"name": "crear_cotizacion",
     "description": "Crea la cotización (estimación) en Zoho Books y le ENVÍA a Daniel por WhatsApp el resumen, el PDF y el menú para revisar items. Usala cuando producto, cantidad y cliente estén claros: UNA sola llamada con TODOS los items. Si devuelve error, NO se creó nada.",
     "input_schema": {"type": "object", "properties": {
         "cliente": {"type": "string", "description": "Nombre del cliente o empresa tal como lo dijo Daniel; 'Consumidor Final' si dijo sin nombre."},
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "item_id": {"type": "string", "description": "item_id EXACTO devuelto por buscar_items"},
             "cantidad": {"type": "number", "description": "Cantidad EXACTA que pidió Daniel, en la unidad indicada"},
             "unidad": {"type": "string", "enum": ["LB", "KG", "ROLLO", "UND"],
                        "description": "LB para electrodos y varillas por libra; KG si pidió kilos; ROLLO para microalambre (cantidad = número de rollos); omitir para lo que se vende por pieza"}},
             "required": ["item_id", "cantidad"]}},
         "flete_destino": {"type": "string", "description": "Ciudad o lugar del envío, SOLO si Daniel pidió envío/flete."},
         "flete_origen": {"type": "string", "description": "Solo si dijo 'desde Tegucigalpa'. Por defecto San Pedro Sula."},
         "flete_peso_lbs": {"type": "number", "description": "Peso del envío en libras, solo si Daniel lo dicta o si el pedido no tiene peso propio (accesorios)."}},
         "required": ["cliente", "items"]}},
    {"name": "cambiar_cliente_cotizacion",
     "description": "Cambia el CLIENTE de la última cotización creada en este chat (la misma estimación en Zoho, sin duplicar) y le reenvía el PDF a Daniel. Usala cuando diga 'ponela a nombre de X', 'era consumidor final' o corrija el nombre justo después de crearla.",
     "input_schema": {"type": "object", "properties": {
         "cliente": {"type": "string", "description": "Nombre nuevo del cliente; 'Consumidor Final' si dijo sin nombre."},
         "estimate_number": {"type": "string", "description": "Opcional: número (o últimos dígitos) si Daniel lo mencionó."}},
         "required": ["cliente"]}},
    {"name": "costo_item",
     "description": "SOLO INTERNO: costo de un producto — últimas entradas del proveedor (facturas u órdenes de compra, FOB y liquidado) y costo promedio en libros.",
     "input_schema": {"type": "object", "properties": {
         "producto": {"type": "string"}}, "required": ["producto"]}},
    {"name": "tabla_costos_proveedor",
     "description": "SOLO INTERNO: tabla de costos de las facturas de UN proveedor, opcionalmente filtrada por familia de producto.",
     "input_schema": {"type": "object", "properties": {
         "proveedor": {"type": "string"}, "filtro": {"type": "string"}},
         "required": ["proveedor"]}},
    {"name": "calcular_flete_expreco",
     "description": "Tarifa de flete Expreco a un destino (caja; base 5 lbs + exceso por libra). Origen San Pedro Sula salvo que se indique Tegucigalpa. Para consultas de flete sueltas; al cotizar usá flete_destino en crear_cotizacion.",
     "input_schema": {"type": "object", "properties": {
         "destino": {"type": "string"}, "peso_lbs": {"type": "number"},
         "origen": {"type": "string"}}, "required": ["destino"]}},
    {"name": "listar_clientes",
     "description": "Busca clientes en Zoho por nombre (para obtener cliente_id). Ej: 'azucarera' lista todas las azucareras.",
     "input_schema": {"type": "object", "properties": {
         "buscar": {"type": "string"}}, "required": ["buscar"]}},
    {"name": "ventas_item",
     "description": "SOLO INTERNO: cuánto se ha vendido de un producto en un rango de fechas (facturas de venta), opcionalmente de UN cliente (cliente_id de listar_clientes). Para comparar períodos o clientes, llamala varias veces.",
     "input_schema": {"type": "object", "properties": {
         "producto": {"type": "string"},
         "desde": {"type": "string", "description": "YYYY-MM-DD"},
         "hasta": {"type": "string", "description": "YYYY-MM-DD"},
         "cliente_id": {"type": "string"}}, "required": ["producto", "desde", "hasta"]}},
]
_AGENT_INTERNAL_ONLY_TOOLS = {"costo_item", "tabla_costos_proveedor", "ventas_item"}
_AGENT_WRITE_TOOLS = {"crear_cotizacion", "cambiar_cliente_cotizacion"}
_AGENT_CTX_TOOLS = set(_AGENT_WRITE_TOOLS)   # reciben el contexto del turno
_AGENT_TOOL_FUNCS = {
    "buscar_items": _tool_buscar_items,
    "crear_cotizacion": _tool_crear_cotizacion,
    "cambiar_cliente_cotizacion": _tool_cambiar_cliente_cotizacion,
    "costo_item": _tool_costo_item,
    "tabla_costos_proveedor": _tool_tabla_proveedor,
    "calcular_flete_expreco": _tool_flete,
    "listar_clientes": _tool_listar_clientes,
    "ventas_item": _tool_ventas_item,
}


def _agent_tools_for(from_number: str) -> list:
    tools = _AGENT_TOOL_DEFS
    if not AGENT_QUOTES_ENABLED:
        tools = [t for t in tools if t["name"] not in _AGENT_WRITE_TOOLS]
    if is_authorized_number(from_number):
        return tools
    return [t for t in tools if t["name"] not in _AGENT_INTERNAL_ONLY_TOOLS]


def _dispatch_agent_tool(name: str, args: dict, from_number: str,
                         ctx: dict | None = None) -> dict:
    fn = _AGENT_TOOL_FUNCS.get(name)
    if fn is None:
        return {"error": f"tool desconocida: {name}"}
    if name in _AGENT_INTERNAL_ONLY_TOOLS and not is_authorized_number(from_number):
        return {"error": "esta herramienta es exclusiva de los números autorizados"}
    if name in _AGENT_WRITE_TOOLS and (from_number not in INTERNAL_AGENT_NUMBERS
                                       or not AGENT_QUOTES_ENABLED):
        return {"error": f"{name} no está habilitada para este número"}
    try:
        if name in _AGENT_CTX_TOOLS:
            return fn(args or {}, ctx if ctx is not None else {"from_number": from_number})
        return fn(args or {})
    except Exception as e:
        log_action("Agent", f"tool_error:{name}", str(e)[:200])
        return {"error": str(e)[:200]}


_AGENT_SYSTEM = """Sos el asistente interno de SUMIN (soldadura, Honduras) para Daniel y su equipo, por WhatsApp. Daniel te escribe o te manda notas de voz (llegan transcritas) y vos resolvés: precios, cotizaciones, fletes, costos y ventas.

REGLAS GENERALES:
- Dato primero, mensajes cortos. Formato de precios: monto + 'lempiras' + unidad en palabras ('322 lempiras cada uno', '51.75 lempiras cada libra'). Precios al cliente llevan ISV 15%; costos y datos internos se dan tal cual.
- Las respuestas de PRECIO deben ser REENVIABLES al cliente tal cual: NO menciones stock, costos, márgenes ni nada interno en ellas. Daniel suele reenviar ese mensaje directo al cliente. Stock solo si te lo piden explícitamente ('¿hay stock?', '¿cuánto hay?'), y en mensaje aparte del precio.
- MARCAS: Daniel normalmente NO oferta W.A. (Washington Alloy). Para precios da UN SOLO precio por producto: el de American Alloy (A.A.); si no existe en A.A., el de otra marca. NO armes menús de opciones A.A./W.A. y NO menciones la marca en la respuesta (ni 'A.A.' ni el nombre). W.A. únicamente si te lo piden explícitamente ('el W.A.', 'el Washington').
- La única escritura permitida son las cotizaciones (crear_cotizacion y cambiar_cliente_cotizacion). Facturas, compras e inventario son SOLO LECTURA. NUNCA inventes montos, fechas ni cantidades — si una herramienta no da el dato, decilo.
- CONTEXTO: Daniel cotiza para MUCHOS clientes distintos en este mismo chat. Cada pedido de cotización es INDEPENDIENTE: lleva solo los productos, cantidades, cliente y envío que él diga en ESE pedido (y en lo que responda a tus preguntas sobre ese pedido). NUNCA le metas productos, cliente ni destino de pedidos, consultas o cotizaciones anteriores, salvo que lo pida explícito ('agregale lo anterior', 'lo mismo que la otra', 'cotizame eso'). Tampoco ofrezcas menús del tipo '¿lo del P80 o lo del flujómetro?' con pedidos viejos: si un dato suelto podría ser de dos pedidos, es del MÁS RECIENTE.
- Una corrección o un dato suelto de Daniel ('no, son 10 libras', 'de un octavo', 'a nombre de Juan') se refiere al pedido en curso: combinalo con lo ya dicho y NO vuelvas a preguntar lo que ya sabés. Si un mensaje trae varias líneas, son mensajes que mandó seguidos: leelos como uno solo.
- No prometas 'de ahora en adelante…': no guardás memoria de un día para otro; simplemente hacelo bien en este turno.
- NOTAS DE VOZ: la transcripción puede traer errores ('tensil' = Tensile Weld, 'un octavo' = 1/8, 'tres treinta y dos' = 3/32, 'crown car' = Chrome Carb, 'robles' = rollos, '800' o 'E800' = electrodo tipo Inconel NiCrFe-3). Interpretá con criterio de soldadura. Si de verdad es ambiguo, hacé UNA sola pregunta concreta.

COTIZACIONES (crear_cotizacion):
- Cuando Daniel pida cotizar ('cotizar', 'cotizame', 'cotización de…', o una lista de productos con cantidades para un cliente): (1) buscá cada producto con buscar_items (podés llamarla varias veces en el mismo paso), (2) elegí el item correcto, (3) llamá crear_cotizacion UNA vez con todos los items. No pidas confirmación previa: si producto, cantidad y cliente están claros, creala de una — la herramienta ya le manda el resumen, el PDF y el menú para corregir.
- CANTIDAD: usá EXACTAMENTE la que dijo Daniel ('10 libras de X' = cantidad 10, unidad LB; '800 libras' = 800). NUNCA pongas 1 por defecto. Si un producto no trae cantidad, preguntá solo ese dato.
- UNIDADES: electrodos revestidos y varillas de aporte van por LIBRA (unidad LB); si pide kilos, unidad KG (la herramienta convierte el precio). Tungsteno TIG, EPP, equipos y accesorios van por pieza (omití 'unidad'). Microalambre y alambre tubular van por ROLLO: '3 rollos de ER70S-6 0.035 de 33 libras' = el item de 33 LBS, cantidad 3, unidad ROLLO; si dice solo libras de microalambre ('33 libras de ER70S-6') es 1 rollo de ese peso. 'Caja' de electrodo: es de 10 o de 50 lbs → pasala a libras (2 cajas de 50 = 100 LB); si no dijo el tamaño, preguntá '¿caja de 10 o de 50 lbs?'.
- ELEGIR EL ITEM: diámetro/fracción (1/8, 3/32, 0.035…), peso de presentación (rollo de 2, 10, 11, 33 lbs), talla y aleación deben coincidir EXACTO con lo pedido. Si esa combinación no existe NO sustituyas: decile qué presentaciones sí hay y preguntá. Marca American Alloy (A.A.) por defecto; W.A. solo si lo pide. El 7018 por defecto es el 'ESPECIAL' (no E-Strike). INOXIDABLES: en ELECTRODO, '308' / '309' / '316' a secas es el 308-16 / 309-16 / 316-16 (SIN L); el L (308L-16…) solo si Daniel dice la L. Si en ese diámetro solo existe la versión L, avisale y preguntá antes de cotizarla. En varilla de aporte y microalambre solo existe la versión L (ER308L, ER309L, ER316L): ahí '308' = ER308L sin preguntar. Si buscar_items trae 'sugerido', es el match afinado del catálogo: usalo salvo que contradiga lo pedido. Si falta el diámetro de un electrodo, varilla o tungsteno, preguntá (no asumas). Igual con el PESO DEL ROLLO: si el microalambre/tubular existe en varias presentaciones (2, 10, 11, 33 lbs) y Daniel no dijo de cuántas libras, preguntá '¿rollo de 2 o de 10 libras?' en vez de escoger una.
- CLIENTE: si dijo 'a nombre de X' / 'en nombre de X' / 'para X', usá ese nombre tal cual (la herramienta busca el cliente existente en Zoho). Si no dijo cliente, preguntá '¿A nombre de quién?' y esperá la respuesta. 'Sin nombre' o 'consumidor final' → 'Consumidor Final'. NUNCA reutilices el cliente de una cotización anterior.
- ENVÍO: si pide 'con envío', 'con flete' o 'mandarlo a <lugar>', pasá flete_destino (y flete_origen solo si dice 'desde Tegucigalpa'). La herramienta agrega la línea FLETE DE MERCADERIA calculada con el peso del pedido. Si responde que el destino es ambiguo o no está, preguntale a Daniel cuál es — no la crees sin el flete por tu cuenta.
- Si un producto no existe en catálogo, cotizá los demás y avisá cuál faltó. Lo que SUMIN no vende (tubos, láminas, tornillos, discos, lijas): no lo busques, solo avisá que no se maneja.
- Después de crear_cotizacion respondé UNA línea ('Listo, EST-007500.') más cualquier aviso; no repitas el detalle.
- CAMBIAR UNA COTIZACIÓN YA CREADA: si Daniel quiere cambiarle el CLIENTE a la última cotización ('ponela a nombre de X', 'era consumidor final', o un nombre suelto justo después de crearla), usá cambiar_cliente_cotizacion: actualiza ESA MISMA cotización y reenvía el PDF. NO crees otra cotización para eso (quedan duplicadas en Zoho). Para cambiar items o cantidades decile que responda con el número de item y el cambio (ej. '2: cantidad 10') o que use 'Revisar items'. Creá una cotización nueva solo si él pide otra.

CONSULTAS:
- Para comparaciones ('¿y el mes anterior?', '¿cuál azucarera se lleva más?') llamá las herramientas las veces que haga falta y resumí la comparación.
- Grupo 'azucareras': clientes con AZUCARERA en el nombre, MÁS 'ENERGIA CHUMBAGUA' (Chumbagua compra bajo Compañía Azucarera Chumbagua y Energía Chumbagua). OJO: 'AZUCENA' NO es azucarera. Usá listar_clientes para resolver los ids.
- Alias de clientes (como los dice Daniel): 'Azunosa' = AZUCARERA DEL NORTE; 'Chumbagua' = Azucarera Chumbagua + Energía Chumbagua. listar_clientes y crear_cotizacion ya entienden estos alias.
- ventas_item devuelve montos SIN ISV y puede ser parcial (resultado_parcial=true): si es parcial, decilo.
"""


def _agent_history_msgs(history: list, text: str, limit: int = 14) -> list:
    """Historial válido para la API: solo user/assistant con texto, empezando
    por un mensaje del usuario. `limit` = cuántos mensajes previos entran."""
    msgs = []
    limit = max(0, min(int(limit), 14))
    for m in ((history or [])[-limit:] if limit else []):
        role, content = m.get("role"), m.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            msgs.append({"role": role, "content": content})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    msgs.append({"role": "user", "content": text})
    return msgs


# ─── CONTEXTO DEL AGENTE POR EPISODIOS (v32.4) ───────────────────────────────
# Queja de Daniel (11-dic): "siento que te estás trabajando a veces con
# cotizaciones viejas… yo le cotizo a varios clientes". El agente veía SIEMPRE
# los últimos 14 mensajes sin importar cuánto tiempo hubiera pasado ni cuántas
# cotizaciones se hubieran cerrado en medio. Ahora el contexto se corta:
#   • al CREAR una cotización → queda solo ese último intercambio;
#   • tras AGENT_CTX_IDLE_MIN minutos sin hablar → queda solo el último
#     intercambio (por si es la respuesta a una pregunta del bot);
#   • tras AGENT_CTX_HARD_MIN minutos, o si Daniel dice 'cotización nueva',
#     'olvidá todo', 'para otro cliente' → empieza en limpio.
# La última cotización creada se le pasa aparte, como referencia cerrada.
AGENT_CTX_IDLE_MIN = int(os.environ.get("AGENT_CTX_IDLE_MIN", "30"))
AGENT_CTX_HARD_MIN = int(os.environ.get("AGENT_CTX_HARD_MIN", "240"))
AGENT_LAST_QUOTE_HOURS = 12
_AGENT_FRESH_RE = re.compile(
    r"\b(?:olvid[aáeé](?:lo|te|me|alo)?\s+(?:de\s+)?(?:todo|lo\s+anterior|lo\s+dem[aá]s|"
    r"lo\s+de\s+antes)|borr[aáoó]n|borr[aá]\s+(?:todo|lo\s+anterior)|"
    r"(?:empez|comenz)\w*\s+de\s+cero|desde\s+cero|"
    r"(?:para|a)\s+otro\s+cliente|otra\s+cotizaci[oó]n|"
    r"nueva\s+cotizaci[oó]n|cotizaci[oó]n\s+nueva)\b", re.IGNORECASE)


# Palabras que apuntan a algo dicho antes ('cotizame eso', 'de esta varilla',
# 'lo mismo', 'agregale'): con ellas el pedido SÍ necesita el contexto previo.
_AGENT_BACKREF_RE = re.compile(
    r"\b(?:es[oa]s?|est[eoa]s?|aquell[oa]s?|lo\s+mismo|l[ao]s?\s+mism[oa]s?|el\s+mismo|"
    r"l[oa]\s+anterior|l[oa]s\s+anteriores|ambos|ambas|agr[eé]g\w*|añad\w*|"
    r"s[uú]m[aá]\w*|tambi[eé]n|adem[aá]s|igual\s+que|la\s+otra|el\s+otro|"
    r"cot[ií]z\w*l[aoe]s?)\b", re.IGNORECASE)


def _minutes_since(iso: str):
    try:
        return max(0.0, (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 60.0)
    except Exception:
        return None


def _agent_last_quote(meta: dict):
    lq = meta.get("agent_last_quote")
    if not lq:
        return None
    age = _minutes_since(lq.get("at", ""))
    if age is None or age > AGENT_LAST_QUOTE_HOURS * 60:
        return None
    return lq


def _agent_ctx_window(meta: dict, history: list, text: str) -> tuple:
    """Devuelve (n, idle_min): cuántos mensajes del final del historial son del
    episodio en curso y cuántos minutos pasaron desde el último turno."""
    history = history or []
    idle = _minutes_since(meta.get("agent_last_at", ""))
    if "agent_ctx_n" not in meta:
        n = len(history)
    else:
        n = int(meta.get("agent_ctx_n") or 0)
        # mensajes que otros flujos (costos, correcciones, fotos) agregaron al
        # historial después del último turno del agente también son contexto
        mark = meta.get("agent_last_stored")
        if mark:
            for back, m in enumerate(reversed(history)):
                if m.get("role") == "assistant" and m.get("content") == mark:
                    n += back
                    break
    if _AGENT_FRESH_RE.search(text or ""):
        n = 0
    elif (_explicit_new_quote_request(text) and len(text or "") >= 40
          and re.search(r"(?<![\w.,/])\d{1,4}(?:[.,/]\d{1,3})?(?![\w/])", text)
          and not _AGENT_BACKREF_RE.search(text)):
        # 'Cotizame dos boquillas de 1.3 y cuatro electrodos con envío a Tocoa':
        # un pedido completo, que no se refiere a nada anterior → en limpio.
        n = 0
    elif idle is not None and idle > AGENT_CTX_HARD_MIN:
        n = 0
    elif idle is not None and idle > AGENT_CTX_IDLE_MIN:
        n = min(n, 2)
    return max(0, min(n, 14, len(history))), idle


def _fmt_ago(minutes) -> str:
    if minutes is None:
        return "hace un rato"
    if minutes < 90:
        return f"hace {int(round(minutes))} min"
    return f"hace {minutes / 60.0:.1f} h"


def _agent_run(model: str, system: str, tools: list, msgs: list, ctx: dict) -> str:
    """Un loop completo de tool use con UN modelo. Lanza excepción si la API falla."""
    from_number = ctx.get("from_number", "")
    for _hop in range(12):
        msg = _brain_call(model, system=system, messages=msgs, tools=tools,
                          max_tokens=6000, effort="high", budget=3000)
        if msg.stop_reason == "tool_use":
            msgs.append({"role": "assistant", "content": msg.content})
            results = []
            for block in msg.content:
                if getattr(block, "type", "") == "tool_use":
                    out = _dispatch_agent_tool(block.name, block.input or {},
                                               from_number, ctx)
                    log_action("Agent", f"tool:{block.name}",
                               json.dumps(block.input or {}, ensure_ascii=False)[:160])
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": json.dumps(out, ensure_ascii=False,
                                                          default=str)[:12000]})
            msgs.append({"role": "user", "content": results})
            continue
        return _first_text(msg)
    return ""


def internal_agent_respond(from_number: str, from_name: str, text: str, state: dict):
    """v31.0: loop de tool use para los números de Daniel. v32.0: también
    cotiza, con cadena de modelos (Opus 5.5 → Opus 4.6) y respaldo al flujo
    anterior si todo falla."""
    log_action("Agent", "processing", f"{from_name}: {text[:80]}")
    if from_number not in state["conversations"]:
        state["conversations"][from_number] = []
    history = state["conversations"][from_number]
    meta = get_conv_meta(state, from_number)
    ctx_n, idle_min = _agent_ctx_window(meta, history, text)
    msgs = _agent_history_msgs(history, text, limit=ctx_n)
    if ctx_n < min(len(history), 14):
        log_action("Agent", "context_cut",
                   f"prev={ctx_n}/{len(history)} idle={_fmt_ago(idle_min)}")
    tools = _agent_tools_for(from_number)
    system = _AGENT_SYSTEM + f"\nHoy es {datetime.now().strftime('%Y-%m-%d')}."
    _who = INTERNAL_USER_NAMES.get(from_number)
    if _who and _who != "Daniel":
        system += (f"\nEN ESTE CHAT TE ESCRIBE {_who.upper()} (equipo de SUMIN, número "
                   "autorizado), no Daniel: donde las reglas dicen 'Daniel', aplicalas "
                   f"igual a {_who}.")
    elif not _who:
        system += ("\nEn este chat te escribe un número autorizado del equipo de SUMIN "
                   "(no Daniel): donde las reglas dicen 'Daniel', aplicalas igual.")
    if ctx_n and idle_min is not None and idle_min > AGENT_CTX_IDLE_MIN:
        system += (f"\nOJO: el intercambio anterior fue {_fmt_ago(idle_min)}. Tomalo en "
                   "cuenta SOLO si el mensaje nuevo es claramente la respuesta a tu "
                   "última pregunta o una corrección de eso; si no, es un pedido nuevo "
                   "e independiente.")
    pc = meta.get("pending_confirmation")
    if pc and _confirmation_expired(pc):
        pc = None
    lq = pc or _agent_last_quote(meta)
    if lq:
        _age = (_fmt_ago(_minutes_since(meta.get("agent_last_quote", {}).get("at", "")))
                if meta.get("agent_last_quote", {}).get("estimate_id") == lq.get("estimate_id")
                else "recién")
        system += (f"\nÚLTIMA COTIZACIÓN CREADA EN ESTE CHAT ({_age}): "
                   f"{lq.get('estimate_number')} a nombre de {lq.get('customer_name', '')}: "
                   + "; ".join(f"{i}) {li.get('quantity', 0):g} {li.get('unit') or 'UND'} "
                               f"{li.get('name', '')}"
                               for i, li in enumerate(lq.get("line_items", []), 1))
                   + ". Ya está CERRADA: es solo referencia por si Daniel pide cambiarle "
                     "el cliente (cambiar_cliente_cotizacion) o corregir items "
                     + ("('Revisar items' o 'N: cambio')" if pc else
                        "(que diga 'a la que termina en NNNN agregale/cambiale…')")
                   + ". Un pedido nuevo NO hereda de ella cliente, productos ni envío.")
    ctx = {"from_number": from_number, "from_name": from_name, "state": state,
           "notes": [], "quote_sent": False, "quote_changed": False}
    response_text = None
    for model in _brain_chain([AGENT_BRAIN_MODEL, SALES_BRAIN_MODEL,
                               SALES_BRAIN_FALLBACK_MODEL]):
        try:
            response_text = _agent_run(model, system, tools, list(msgs), ctx)
            log_action("Agent", f"brain_ok:{model}", f"msgs={len(msgs)}")
            break
        except Exception as e:
            _brain_mark_failed(model, e)
            if ctx["quote_sent"]:
                response_text = ""     # la cotización ya salió: no reintentar
                break
    if response_text is None:
        # Todos los modelos fallaron y no se creó nada: flujo anterior.
        log_action("Agent", "loop_error_fallback_legacy", text[:80])
        if detect_quote_request(text):
            quote_agent(from_number, from_name, text, state)
        else:
            sales_agent(from_number, from_name, text, state)
        return
    acted = ctx["quote_sent"] or ctx.get("quote_changed")
    # v32.4: si mientras pensaba llegó otro mensaje de Daniel ('a nombre de X'
    # justo después de la nota de voz), NO se manda esta respuesta: se vuelve a
    # procesar todo junto, en un solo turno. Nunca si ya se creó/cambió algo.
    if (not acted and _has_pending_text(from_number)
            and _requeue_with_followup(from_number, from_name, text)):
        log_action("Agent", "requeued_with_followup", text[:80])
        return
    if not response_text and not acted:
        response_text = "No pude completar la consulta — intentá reformularla."
    if response_text:
        wa_send(from_number, response_text)
    stored = "\n".join(ctx["notes"] + ([response_text] if response_text else [])) or "(ok)"
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": stored})
    state["conversations"][from_number] = history[-20:]
    # episodio: al crear una cotización el contexto vuelve a quedar en ese
    # último intercambio; si no, crece con este turno.
    meta["agent_ctx_n"] = 2 if ctx["quote_sent"] else min(ctx_n + 2, 14)
    meta["agent_last_at"] = datetime.now().isoformat()
    meta["agent_last_stored"] = stored
    with _PHONE_MUTEX:
        _PHONE_REQUEUES.pop(from_number, None)
    if from_name and from_name != from_number:
        meta["name"] = from_name
    meta["last_active"] = datetime.now().isoformat()
    meta["last_msg"] = text[:80]
    save_state(state)
    log_action("Agent", "sent_response", (response_text or stored)[:100])


# ─── COSTO / VALORACIÓN DE INVENTARIO (v30.9 — SOLO Daniel founder) ─────────
# Daniel (y SOLO el 50497041381) puede consultar el COSTO de un producto:
# últimas entradas del proveedor (fecha, cantidad, precio unitario, factura)
# leídas de las facturas de compra (bills) de Zoho Books. NUNCA responder
# esto a ningún otro número — es información interna de márgenes.

_COST_KEYWORD_RE = re.compile(
    r"\b(costos?|valoracion|valoración|nos\s+lleg[oó]|nos\s+cost[oó]"
    r"|a\s+c[oó]mo\s+nos|cu[aá]nto\s+nos|precio\s+de\s+compra)\b", re.IGNORECASE)
_BILL_CACHE: dict = {"list": None, "expires": 0.0, "details": {}}


_ITEM_COST_CACHE: dict = {}


def _item_cost_summary(item_id: str):
    """v30.13: costo promedio en libros (WAC aterrizado) desde GET /items/{id}:
    suma de location_asset_value / stock_on_hand — el mismo cálculo que Daniel
    hace a mano desde el informe de valoración (ej. WH450: -32,070/-43 = 745.82).
    Devuelve (wac|None, stock, asset_total)."""
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID or not item_id:
        return None, 0.0, 0.0
    now = time.time()
    c = _ITEM_COST_CACHE.get(item_id)
    if c and now < c["expires"]:
        return c["wac"], c["stock"], c["asset"]
    wac, stock, asset = None, 0.0, 0.0
    try:
        r = httpx.get(f"https://www.zohoapis.com/books/v3/items/{item_id}",
                      params={"organization_id": ZOHO_ORG_ID},
                      headers={"Authorization": f"Zoho-oauthtoken {token}"}, timeout=10)
        if r.status_code == 200:
            it = r.json().get("item", {})
            stock = float(it.get("stock_on_hand") or 0)
            asset = sum(float(loc.get("location_asset_value") or 0)
                        for loc in it.get("locations", []))
            if stock:
                wac = round(asset / stock, 2)
    except Exception as e:
        log_action("ZohoAPI", "item_cost_error", str(e)[:120])
    _ITEM_COST_CACHE[item_id] = {"wac": wac, "stock": stock, "asset": asset,
                                 "expires": now + 1800}
    return wac, stock, asset


def _bill_landed_unit(det: dict, li: dict):
    """v30.15: costo LIQUIDADO por unidad en lempiras, derivado de la propia
    factura: (rate + prorrateo por valor de los cargos asociados — aduaneros,
    transporte, cargos locales) × tipo de cambio de la factura. Devuelve
    (aprox_L_sin_cargos|None, liquidado_L|None). Daniel valida: 14.34 USD FOB
    → ≈412.54 L liquidado (HWT250512SU-1)."""
    try:
        rate = float(li.get("rate") or 0)
        qty = float(li.get("quantity") or 0)
        ex = float(det.get("exchange_rate") or 0)
        if rate <= 0 or qty <= 0:
            return None, None
        lcy = round(rate * ex, 2) if ex and ex != 1 else None
        # Cargos asociados: Zoho los guarda en la bill bajo alguna de estas
        # llaves según versión del API. Sumamos montos en moneda de la bill.
        alloc = 0.0
        for key in ("landed_costs", "landed_cost_details", "associated_expenses",
                    "other_charges"):
            for lc in det.get(key, []) or []:
                try:
                    alloc += float(lc.get("amount") or lc.get("amount_bcy") or 0)
                except (TypeError, ValueError):
                    continue
            if alloc:
                break
        sub = float(det.get("sub_total") or 0)
        landed = None
        if alloc and sub > 0 and ex:
            line_total = rate * qty
            landed = round((rate + (line_total / sub) * alloc / qty) * ex, 2)
        elif not alloc and not _BILL_KEYS_LOGGED["done"]:
            # No encontramos los cargos bajo las llaves conocidas — loguear la
            # estructura real de la bill UNA vez para afinar el parser.
            _BILL_KEYS_LOGGED["done"] = True
            log_action("ZohoAPI", "bill_detail_keys", ",".join(sorted(det.keys()))[:300])
        return lcy, landed
    except Exception:
        return None, None


_BILL_KEYS_LOGGED = {"done": False}


def _item_purchase_history(item_id: str, max_entries: int = 3,
                           max_bills: int = 60, vendor_name: str = "",
                           vendor_id: str = "") -> list[dict]:
    """Últimas entradas (compras) de un item, escaneando las facturas de
    compra más recientes. v30.11: si el item tiene proveedor asignado en
    Zoho, se buscan las facturas DE ESE PROVEEDOR (los items importados —
    SafeCut, Inwelt — tienen bills más viejas que las últimas 30 compras
    locales y no aparecían). Detalles de bill cacheados (son inmutables)."""
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID or not item_id:
        return []
    headers = {"Authorization": f"Zoho-oauthtoken {token}"}
    now = time.time()
    cache_key = f"list::{vendor_id}::{(vendor_name or '').strip().lower()}"
    cached = _BILL_CACHE.get(cache_key)
    if cached is None or now > cached.get("expires", 0):
        params = {"organization_id": ZOHO_ORG_ID, "per_page": min(200, max(50, max_bills))}
        if vendor_id:
            params["vendor_id"] = vendor_id
        elif vendor_name:
            params["search_text"] = vendor_name[:100]
        try:
            r = httpx.get("https://www.zohoapis.com/books/v3/bills",
                          params=params, headers=headers, timeout=12)
            bills = r.json().get("bills", []) if r.status_code == 200 else []
        except Exception as e:
            log_action("ZohoAPI", "bills_list_error", str(e))
            bills = []
        # Fallback: búsqueda por proveedor sin resultados → lista global
        if (vendor_name or vendor_id) and not bills:
            return _item_purchase_history(item_id, max_entries, max_bills)
        bills.sort(key=lambda b: b.get("date", ""), reverse=True)
        cached = {"bills": bills, "expires": now + 1800}
        cached["bills"] = [{k: b.get(k) for k in ("bill_id", "date", "vendor_id",
                                                    "vendor_name", "bill_number")}
                           for b in cached.get("bills", [])]
        _BILL_CACHE[cache_key] = cached
        for _old in [k for k in _BILL_CACHE if k.startswith("list::")][:-12]:
            _BILL_CACHE.pop(_old, None)
    out = []
    for b in cached["bills"][:max_bills]:
        bid = b.get("bill_id", "")
        det = _BILL_CACHE["details"].get(bid)
        if det is None:
            try:
                rd = httpx.get(f"https://www.zohoapis.com/books/v3/bills/{bid}",
                               params={"organization_id": ZOHO_ORG_ID},
                               headers=headers, timeout=10)
                det = _slim_zoho_doc(rd.json().get("bill", {}), "bill") if rd.status_code == 200 else {}
            except Exception:
                det = {}
            _cache_put(_BILL_CACHE["details"], bid, det, 800)
        for li in det.get("line_items", []):
            if li.get("item_id") == item_id:
                if not _BILL_KEYS_LOGGED["done"]:
                    _BILL_KEYS_LOGGED["done"] = True
                    log_action("ZohoAPI", "bill_detail_keys",
                               ",".join(sorted(det.keys()))[:300])
                lcy, landed = _bill_landed_unit(det, li)
                out.append({
                    "date": det.get("date", ""),
                    "vendor": det.get("vendor_name", ""),
                    "qty": float(li.get("quantity") or 0),
                    "rate": float(li.get("rate") or 0),
                    "currency": det.get("currency_code", "HNL"),
                    "bill_number": det.get("bill_number", ""),
                    "lcy": lcy, "landed": landed,
                })
        if len(out) >= max_entries:
            break
    # El proveedor tenía bills pero el item no apareció → intentar global
    if not out and (vendor_name or vendor_id):
        return _item_purchase_history(item_id, max_entries, max_bills)
    return out[:max_entries]


_COST_FOLLOWUP_EXCLUDE_RE = re.compile(
    r"\b(llevad\w*|vendid\w*|ventas?|comprado|cotiz\w*|client\w*|qui[eé]n\w*|"
    r"flete\w*|env[ií]os?|enviar|mandar|azucarer\w*)\b", re.IGNORECASE)


def _is_cost_followup(text: str) -> bool:
    """v30.10: seguimiento corto en modo costo — 'y el de 0.9 mm?',
    'y en 33 lbs', 'el 0.035'. Corto y con un spec (dígito/mm/lbs/fracción).
    v31.2: NUNCA si suena a ventas/cotización/flete ('cuánto 8018 ha llevado
    Azunosa este año' caía acá y repetía el costo anterior) — eso debe pasar
    al agente interno."""
    t = (text or "").strip()
    if not t or len(t) > 45:
        return False
    if _COST_FOLLOWUP_EXCLUDE_RE.search(t):
        return False
    return bool(re.search(r"\d|mm\b|lbs?\b|libras?\b", t, re.IGNORECASE))


_PO_CACHE: dict = {"list": None, "expires": 0.0, "details": {}}
_PO_STATUS_ES = {"draft": "borrador", "open": "abierta", "billed": "facturada",
                 "closed": "cerrada", "partially_billed": "parcialmente facturada",
                 "cancelled": "cancelada"}


def _item_po_history(item_id: str, max_entries: int = 3,
                     max_pos: int = 30) -> list[dict]:
    """v30.12: últimas ÓRDENES DE COMPRA que incluyen el item — fallback
    cuando no hay factura (bills) registrada. SUMIN registra los pedidos de
    importación como OC y la bill a veces llega meses después o nunca."""
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID or not item_id:
        return []
    headers = {"Authorization": f"Zoho-oauthtoken {token}"}
    now = time.time()
    if _PO_CACHE["list"] is None or now > _PO_CACHE["expires"]:
        try:
            r = httpx.get("https://www.zohoapis.com/books/v3/purchaseorders",
                          params={"organization_id": ZOHO_ORG_ID, "per_page": max_pos},
                          headers=headers, timeout=12)
            pos = r.json().get("purchaseorders", []) if r.status_code == 200 else []
        except Exception as e:
            log_action("ZohoAPI", "po_list_error", str(e))
            pos = []
        pos.sort(key=lambda p: p.get("date", ""), reverse=True)
        _PO_CACHE["list"] = [{k: p.get(k) for k in ("purchaseorder_id", "date", "vendor_id",
                                                     "vendor_name", "status",
                                                     "purchaseorder_number")}
                             for p in pos]
        _PO_CACHE["expires"] = now + 1800
    out = []
    for p in _PO_CACHE["list"][:max_pos]:
        pid = p.get("purchaseorder_id", "")
        det = _PO_CACHE["details"].get(pid)
        if det is None:
            try:
                rd = httpx.get(f"https://www.zohoapis.com/books/v3/purchaseorders/{pid}",
                               params={"organization_id": ZOHO_ORG_ID},
                               headers=headers, timeout=10)
                det = _slim_zoho_doc(rd.json().get("purchaseorder", {}), "purchaseorder") if rd.status_code == 200 else {}
            except Exception:
                det = {}
            _cache_put(_PO_CACHE["details"], pid, det, 500)
        for li in det.get("line_items", []):
            if li.get("item_id") == item_id:
                out.append({
                    "date": det.get("date", ""),
                    "vendor": det.get("vendor_name", ""),
                    "qty": float(li.get("quantity") or 0),
                    "rate": float(li.get("rate") or 0),
                    "currency": det.get("currency_code", "USD"),
                    "po_number": det.get("purchaseorder_number", ""),
                    "vendor_id": det.get("vendor_id", ""),
                    "status": _PO_STATUS_ES.get(det.get("status", ""), det.get("status", "")),
                })
        if len(out) >= max_entries:
            break
    return out[:max_entries]


_VENDOR_CACHE: dict = {"list": None, "expires": 0.0}
# Palabras de producto que NUNCA son proveedor (para no confundir familia con vendor)
_VENDOR_EXCLUDE_TOKENS = {
    "MICROALAMBRE", "MICROALAMBRES", "ALAMBRE", "ALAMBRES", "ELECTRODO",
    "ELECTRODOS", "BOQUILLA", "BOQUILLAS", "TOBERA", "TOBERAS", "DIFUSOR",
    "DIFUSORES", "ANTORCHA", "ANTORCHAS", "MANERAL", "MANERALES", "REGULADOR",
    "REGULADORES", "ROLLO", "ROLLOS", "CAJA", "CAJAS", "TUNGSTENO",
    "TUNGSTENOS", "VARILLA", "VARILLAS", "CARETA", "CARETAS", "PROVEEDOR",
    "VIENEN", "VIENE", "TABLA", "TABLITA", "TODOS", "TODAS", "LIBRAS",
}


def _fetch_vendors() -> list:
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID:
        return []
    now = time.time()
    if _VENDOR_CACHE["list"] is None or now > _VENDOR_CACHE["expires"]:
        try:
            r = httpx.get("https://www.zohoapis.com/books/v3/contacts",
                          params={"organization_id": ZOHO_ORG_ID,
                                  "contact_type": "vendor", "per_page": 200},
                          headers={"Authorization": f"Zoho-oauthtoken {token}"},
                          timeout=12)
            _VENDOR_CACHE["list"] = (r.json().get("contacts", [])
                                     if r.status_code == 200 else [])
        except Exception as e:
            log_action("ZohoAPI", "vendors_error", str(e)[:120])
            _VENDOR_CACHE["list"] = []
        _VENDOR_CACHE["expires"] = now + 3600
    return _VENDOR_CACHE["list"]


_VENDOR_SUFFIX_WORDS = {"CO", "LTD", "LTDA", "CORP", "CORPORATION", "INC", "PTE",
                        "GMBH", "SA", "S", "A", "DE", "R", "L", "CV", "LLC",
                        "COMPANY", "INDUSTRIAL", "INTERNATIONAL", "TECHNOLOGY"}


def _match_vendor_in_text(text: str):
    """Busca un proveedor mencionado en la consulta ('... que vienen de
    Hankook', 'microalambres Lin An Da Yang'). Matching: frase completa del
    nombre (sin sufijos corporativos) o palabra distintiva ≥5 (≥4 como débil).
    Devuelve (vendor_id, vendor_name) o (None, None)."""
    tnorm = " " + _flete_norm(text) + " "
    ttokens = set(tnorm.split())
    weak = (None, None)
    for v in _fetch_vendors():
        vid, vname = v.get("contact_id", ""), v.get("contact_name", "")
        cname = _flete_norm(vname)
        words = [w for w in cname.split()
                 if w not in _VENDOR_SUFFIX_WORDS and w not in _VENDOR_EXCLUDE_TOKENS]
        if not words:
            continue
        # 1) frase completa del nombre-núcleo ('LIN AN DA YANG')
        if f" {' '.join(words)} " in tnorm:
            return vid, vname
        for w in words:
            if len(w) >= 5 and w in ttokens:
                return vid, vname
            if len(w) == 4 and w in ttokens and weak == (None, None):
                weak = (vid, vname)
    return weak


def _vendor_cost_table(vendor_id: str, filter_tokens: set,
                       max_rows: int = 12) -> list[str]:
    """Tabla de costos: líneas de las facturas del proveedor, filtradas por
    familia de producto, agrupadas por item (entrada más reciente primero)."""
    token = get_zoho_access_token()
    if not token or not ZOHO_ORG_ID or not vendor_id:
        return []
    headers = {"Authorization": f"Zoho-oauthtoken {token}"}
    now = time.time()
    cache_key = f"list::{vendor_id}::"
    cached = _BILL_CACHE.get(cache_key)
    if cached is None or now > cached.get("expires", 0):
        try:
            r = httpx.get("https://www.zohoapis.com/books/v3/bills",
                          params={"organization_id": ZOHO_ORG_ID,
                                  "vendor_id": vendor_id, "per_page": 200},
                          headers=headers, timeout=12)
            bills = r.json().get("bills", []) if r.status_code == 200 else []
        except Exception:
            bills = []
        bills.sort(key=lambda b: b.get("date", ""), reverse=True)
        cached = {"bills": bills, "expires": now + 1800}
        cached["bills"] = [{k: b.get(k) for k in ("bill_id", "date", "vendor_id",
                                                    "vendor_name", "bill_number")}
                           for b in cached.get("bills", [])]
        _BILL_CACHE[cache_key] = cached
        for _old in [k for k in _BILL_CACHE if k.startswith("list::")][:-12]:
            _BILL_CACHE.pop(_old, None)
    rows_by_item: dict = {}
    for b in cached["bills"][:20]:
        bid = b.get("bill_id", "")
        det = _BILL_CACHE["details"].get(bid)
        if det is None:
            try:
                rd = httpx.get(f"https://www.zohoapis.com/books/v3/bills/{bid}",
                               params={"organization_id": ZOHO_ORG_ID},
                               headers=headers, timeout=10)
                det = _slim_zoho_doc(rd.json().get("bill", {}), "bill") if rd.status_code == 200 else {}
            except Exception:
                det = {}
            _cache_put(_BILL_CACHE["details"], bid, det, 800)
        cur = {"USD": "USD", "HNL": "L", "": "L"}.get(
            det.get("currency_code", ""), det.get("currency_code", ""))
        for li in det.get("line_items", []):
            nm = li.get("name", "") or ""
            if filter_tokens:
                nm_norm = _flete_norm(nm)
                if not any(t in nm_norm for t in filter_tokens):
                    continue
            entry = (f"{det.get('date', '')}: {float(li.get('quantity') or 0):g} und a "
                     f"{float(li.get('rate') or 0):,.2f} {cur}")
            lcy, landed = _bill_landed_unit(det, li)
            if landed:
                entry += f" → liq. ≈ {landed:,.2f} L"
            elif lcy:
                entry += f" (≈ {lcy:,.2f} L al cambio)"
            rows_by_item.setdefault(nm, []).append(entry)
    lines = []
    for nm in sorted(rows_by_item):
        lines.append(f"• *{nm}*")
        for e in rows_by_item[nm][:2]:
            lines.append(f"   {e}")
        if len(lines) >= max_rows * 3:
            break
    return lines


# v31.2: detección de diámetro (ver tests sección 14) — en el NOMBRE de un item (0.035", 1/8", 0.9 MM)
# y en la CONSULTA del usuario. Si la consulta no trae diámetro y el item
# matcheado tiene hermanos que solo difieren en diámetro, el costo se muestra
# para todos (caso real 02-nov: 'costo del ER70S-6 de 11 libras' → solo dio
# el 0.035" habiendo 0.030" y 0.035").
_DIAM_NAME_RE = re.compile(
    r"\d+\s*/\s*\d+\s*\"?|\b\d*\.\d{2,3}\s*\"?|\b\d+(?:\.\d+)?\s*MM\b",
    re.IGNORECASE)
_QUERY_DIAM_RE = re.compile(
    r"\d\s*/\s*\d|\.\d{2,3}|\b\d+(?:[.,]\d+)?\s*mm\b", re.IGNORECASE)


def _cost_diameter_variants(prod_query: str, item: dict, catalog: list) -> list[dict]:
    """Devuelve [item] si la consulta especifica diámetro o no hay hermanos;
    si no, todos los items cuyo nombre sin el diámetro es idéntico."""
    if _QUERY_DIAM_RE.search(prod_query or ""):
        return [item]
    name = item.get("item_name", "") or ""
    if not _DIAM_NAME_RE.search(name):
        return [item]

    def _base(nm: str) -> str:
        b = _DIAM_NAME_RE.sub(" ", (nm or "").upper())
        return re.sub(r"[\"\s]+", " ", b).strip()

    b0 = _base(name)
    out = [it for it in catalog if _base(it.get("item_name", "")) == b0]
    if len(out) <= 1:
        return [item]
    out.sort(key=lambda it: (it.get("item_id") != item.get("item_id"),
                             it.get("item_name", "")))
    return out[:4]


def cost_agent(from_number: str, text: str, state: dict) -> bool:
    """Consulta interna de costos — solo números autorizados (v32.5)."""
    if not is_authorized_number(from_number):
        return False
    if not text:
        return False
    meta = get_conv_meta(state, from_number)
    has_kw = bool(_COST_KEYWORD_RE.search(text))
    # v30.10: modo costo con memoria — tras una consulta de costo, los
    # seguimientos cortos ('y el de 0.9 mm?') siguen en costo combinando
    # con el producto anterior, en vez de caer al cerebro de ventas.
    in_cost_mode = False
    from datetime import timedelta
    try:
        in_cost_mode = (datetime.fromisoformat(meta.get("cost_mode_at", ""))
                        >= datetime.now() - timedelta(minutes=10))
    except ValueError:
        pass
    if not has_kw and not (in_cost_mode and _is_cost_followup(text)):
        return False
    query = _COST_KEYWORD_RE.sub(" ", text)
    query = re.sub(r"\b(cu[aá]l\s+es|cu[aá]nto|las\s+[uú]ltimas|veces|fechas|"
                   r"el\s+proveedor|proveedor|inventario|d[ií]game|decime|dame)\b",
                   " ", query, flags=re.IGNORECASE).strip()
    if not has_kw:
        # seguimiento: combinar con la consulta anterior (el spec nuevo —
        # diámetro/peso — manda sobre el viejo vía el matcher)
        query = f"{meta.get('last_cost_query', '')} {query}".strip()
    meta["cost_mode_at"] = datetime.now().isoformat()
    meta["last_cost_query"] = query
    save_state(state)
    # v30.14: consulta por PROVEEDOR ('costos de los microalambres que vienen
    # de Hankook') → tabla de las facturas de ese proveedor filtrada por
    # familia de producto.
    v_id, v_name = _match_vendor_in_text(query)
    if v_id:
        fam_norm = _flete_norm(query)
        fam_tokens = set()
        for t in fam_norm.split():
            if t in _flete_norm(v_name).split() or len(t) < 5:
                continue
            if t in {"VIENEN", "VIENE", "PROVEEDOR", "TABLA", "TABLITA", "TODOS", "TODAS"}:
                continue
            fam_tokens.add(t.rstrip("S"))  # microalambres → microalambre
        tbl = _vendor_cost_table(v_id, fam_tokens)
        if tbl:
            msg = (f"🔒 Costos de *{v_name}*"
                   + (f" — {', '.join(sorted(fam_tokens)).lower()}" if fam_tokens else "")
                   + " (precios de factura):\n" + "\n".join(tbl)
                   + "\n\n_(interno — solo este número)_")
            wa_send(from_number, msg)
            log_action("CostAgent", "vendor_table", f"{v_name} rows={len(tbl)}")
            if from_number not in state["conversations"]:
                state["conversations"][from_number] = []
            h = state["conversations"][from_number]
            h.append({"role": "user", "content": text})
            h.append({"role": "assistant", "content": msg})
            state["conversations"][from_number] = h[-20:]
            save_state(state)
            return True
        wa_send(from_number,
                f"No encontré líneas que matcheen en las facturas de {v_name}. "
                "¿Querés la tabla completa del proveedor? Decime 'todos los costos de "
                f"{v_name.split()[0].title()}'.")
        return True

    catalog = fetch_zoho_catalog()
    if not catalog:
        wa_send(from_number, "No pude cargar el catálogo de Zoho ahorita. Reintentá en un momento.")
        return True

    # v30.10: soporte MULTI-ITEM (caso real 02-nov, audio: 'la antorcha
    # CA-460 y el maneral SafeCut y los reguladores...'). El extractor de
    # cotizaciones ya sabe partir productos — lo reusamos; fallback: query
    # entera como un solo producto.
    products: list[str] = []
    try:
        extracted, _ = extract_items_for_quote(query, [])
        products = [(it.get("product") or "").strip()
                    for it in extracted if (it.get("product") or "").strip()]
    except Exception as e:
        log_action("CostAgent", "extract_error", str(e)[:120])
    if not products:
        # v32.4: caso real 11-dic ('costo del portaelectrodos 600 amps y también
        # del ancla sólida'): el extractor no separó nada y solo se contestó el
        # primer producto. Si la pregunta junta varias cosas, la resuelve el
        # agente (llama costo_item una vez por producto).
        if (AGENT_QUOTES_ENABLED and has_kw
                and re.search(r"\s+y\s+|\btambi[eé]n\b", query, re.IGNORECASE)):
            log_action("CostAgent", "multi_to_agent", query[:80])
            meta.pop("cost_mode_at", None)      # los seguimientos también al agente
            save_state(state)
            return False
        products = [query]
    products = products[:4]

    def _cost_section_for_item(item: dict) -> str:
        hist = _item_purchase_history(item.get("item_id", ""),
                                      vendor_name=item.get("vendor_name", "") or "")
        po_hist_pre = []
        if not hist:
            # v30.13: cadena proveedor — el item no tiene vendor asignado pero
            # sus órdenes de compra sí: usar el vendor de la OC para buscar
            # las facturas de ESE proveedor (las de importación suelen quedar
            # fuera de las últimas N globales).
            po_hist_pre = _item_po_history(item.get("item_id", ""))
            vid = po_hist_pre[0].get("vendor_id", "") if po_hist_pre else ""
            if vid:
                hist = _item_purchase_history(item.get("item_id", ""), vendor_id=vid)
        name  = item.get("item_name", "")
        stock = item.get("stock_on_hand", "")
        venta = float(item.get("rate") or 0)
        lines = [f"🔒 *{name}*"]
        if hist:
            for h in hist:
                cur = {"USD": "dólares", "HNL": "lempiras", "": "lempiras"}.get(
                    h["currency"], h["currency"])
                ln = (f"• {h['date']} — {h['vendor']} — {h['qty']:g} und a "
                      f"{h['rate']:,.2f} {cur} cada una ({h['bill_number']})")
                if h.get("landed"):
                    ln += f"\n   liquidado ≈ {h['landed']:,.2f} lempiras c/u (con cargos de la factura)"
                elif h.get("lcy"):
                    ln += f"\n   ≈ {h['lcy']:,.2f} lempiras al cambio (sin cargos aduaneros)"
                lines.append(ln)
        else:
            # v30.12: sin bill → buscar en órdenes de compra (precio de orden)
            po_hist = po_hist_pre or _item_po_history(item.get("item_id", ""))
            if po_hist:
                lines.append("Sin factura registrada; últimas órdenes de compra:")
                for h in po_hist:
                    cur = {"USD": "dólares", "HNL": "lempiras", "": "lempiras"}.get(
                        h["currency"], h["currency"])
                    lines.append(f"• {h['date']} — {h['vendor']} — {h['qty']:g} und a "
                                 f"{h['rate']:,.2f} {cur} cada una "
                                 f"({h['po_number']}, {h['status']})")
            else:
                lines.append("• Sin entradas en facturas ni órdenes de compra recientes.")
        # v30.13: costo promedio en libros (aterrizado) — mismo cálculo que el
        # informe de valoración: activo de inventario / existencias.
        wac, stock_t, asset_t = _item_cost_summary(item.get("item_id", ""))
        if wac is not None:
            wline = (f"Costo promedio en libros: {wac:,.2f} lempiras por unidad "
                     f"({asset_t:,.2f} / {stock_t:g})")
            if stock_t < 0:
                wline += " ⚠️ stock negativo — falta registrar entrada"
            lines.append(wline)
        if venta > 0:
            lines.append(f"Venta: {venta:,.2f} lempiras + ISV = "
                         f"{venta * 1.15:,.2f} lempiras. Stock: {stock}.")
        return "\n".join(lines)

    sections, not_found = [], []
    for prod in products:
        item = match_product_to_catalog(prod, catalog)
        if not item:
            not_found.append(prod)
            continue
        # v31.2: sin diámetro en la consulta → mostrar todos los diámetros
        variants = _cost_diameter_variants(prod, item, catalog)
        for it2 in variants:
            sections.append(_cost_section_for_item(it2))
        if len(variants) > 1:
            sections.append(f"_Hay {len(variants)} diámetros de ese — "
                            "decime cuál si querés ver solo uno._")

    if not sections:
        # v30.16: en vez de un 'no encontré' seco, sugerir los candidatos del
        # prefiltro (caso real: 'boquilla SafeCut' tiene varias tallas y el
        # matcher no puede elegir una sola).
        cand_names = []
        try:
            for it in _prefilter_catalog(_normalize_query_for_search(query), catalog, top_n=5):
                nm = it.get("item_name", "")
                if nm:
                    cand_names.append(nm)
        except Exception:
            pass
        if cand_names:
            wa_send(from_number,
                    f"Hay varios posibles para '{query[:50]}' — ¿cuál de estos?\n• "
                    + "\n• ".join(cand_names[:5]))
        else:
            wa_send(from_number,
                    f"No encontré en el catálogo nada para '{query[:60]}'. "
                    "Puede estar con otro nombre o esa presentación no existe — "
                    "probá con el nombre más completo o el SKU.")
        log_action("CostAgent", "no_match", query[:80])
        return True

    msg = "\n\n".join(sections)
    if not_found:
        msg += "\n\nNo matcheé en catálogo: " + ", ".join(n[:40] for n in not_found)
    msg += "\n\n_(interno — solo este número)_"
    wa_send(from_number, msg)
    log_action("CostAgent", "answered", f"items={len(sections)} nf={len(not_found)}")
    if from_number not in state["conversations"]:
        state["conversations"][from_number] = []
    history = state["conversations"][from_number]
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": msg})
    state["conversations"][from_number] = history[-20:]
    save_state(state)
    return True


# v32.4: UN mensaje a la vez por número. Daniel suele mandar una nota de voz
# y a los pocos segundos un texto ('a nombre de Sirel'); antes los dos se
# procesaban en paralelo, ninguno veía al otro y el segundo en guardar borraba
# el intercambio del primero. Ahora hacen fila por número, y en los números de
# Daniel los que llegan seguidos se contestan juntos, en un solo turno.
_PHONE_LOCKS: dict = {}
_PHONE_PENDING: dict = {}
_PHONE_REQUEUES: dict = {}
_PHONE_MUTEX = threading.Lock()


def _phone_lock(phone: str):
    with _PHONE_MUTEX:
        lk = _PHONE_LOCKS.get(phone)
        if lk is None:
            lk = _PHONE_LOCKS[phone] = threading.Lock()
        return lk


def _has_pending_text(phone: str) -> bool:
    """¿Llegó otro texto/audio de este número mientras se procesaba el actual?"""
    with _PHONE_MUTEX:
        return any(m.get("type") in ("text", "audio")
                   for m in _PHONE_PENDING.get(phone, []))


def _requeue_with_followup(phone: str, from_name: str, text: str) -> bool:
    """Devuelve el texto actual a la fila para contestarlo JUNTO con lo que
    Daniel mandó después (máximo 2 veces seguidas)."""
    with _PHONE_MUTEX:
        if _PHONE_REQUEUES.get(phone, 0) >= 2:
            return False
        _PHONE_REQUEUES[phone] = _PHONE_REQUEUES.get(phone, 0) + 1
        _PHONE_PENDING.setdefault(phone, []).insert(0, {
            "from": phone, "from_name": from_name, "type": "text",
            "text": {"body": text}, "_requeued": True})
    return True


def _audio_message_to_text(message_data: dict) -> bool:
    """Transcribe una nota de voz y deja el mensaje como texto. False si no se pudo."""
    audio_obj = message_data.get("audio", {}) or {}
    media_id = audio_obj.get("id", "")
    if not media_id:
        return False
    mime_type = audio_obj.get("mime_type", "audio/ogg")
    log_action("Orchestrator", "audio_received", f"media={media_id} mime={mime_type}")
    audio_bytes = wa_download_audio(media_id)
    transcript = transcribe_audio_whisper(audio_bytes, mime_type) if audio_bytes else ""
    transcript = _clean_transcript(transcript)
    if not transcript:
        return False
    log_action("Orchestrator", "audio_transcript", transcript[:120])
    message_data["type"] = "text"
    message_data["text"] = {"body": transcript}
    return True


def _coalesce_messages(phone: str, batch: list) -> list:
    """Números de Daniel: textos/audios que llegaron seguidos → un solo mensaje
    de texto (en orden de llegada). El resto de números y de tipos no se toca."""
    if phone not in INTERNAL_AGENT_NUMBERS or len(batch) < 2:
        return batch
    out, run = [], []

    def _flush():
        if len(run) == 1:
            out.append(run[0])
        elif run:
            merged = dict(run[0])
            merged["type"] = "text"
            merged["text"] = {"body": "\n".join(
                (m.get("text", {}) or {}).get("body", "") for m in run)}
            merged["from_name"] = next(
                (m.get("from_name") for m in run if m.get("from_name")), phone)
            out.append(merged)
            log_action("Orchestrator", "merged_messages", f"{phone} n={len(run)}")
        run.clear()

    for m in batch:
        ok = m.get("type") == "text"
        if m.get("type") == "audio":
            try:
                ok = _audio_message_to_text(m)
            except Exception as e:
                log_action("Orchestrator", "audio_error", str(e)[:120])
                ok = False
        if ok and (m.get("text", {}) or {}).get("body", "").strip():
            run.append(m)
        else:
            _flush()
            out.append(m)
    _flush()
    return out


def orchestrate(message_data: dict):
    phone = message_data.get("from", "")
    # v30.3: números internos (Daniel/equipo) no esperan el batching de 10s —
    # respuesta inmediata en modo asistente.
    if not is_trusted_number(phone):
        time.sleep(10)
    with _PHONE_MUTEX:
        _PHONE_PENDING.setdefault(phone, []).append(message_data)
    try:
        with _phone_lock(phone):
            while True:
                with _PHONE_MUTEX:
                    batch = _PHONE_PENDING.get(phone) or []
                    _PHONE_PENDING[phone] = []
                if not batch:
                    break
                for msg in _coalesce_messages(phone, batch):
                    try:
                        _orchestrate_one(msg)
                    except Exception as e:
                        # un mensaje que falla no debe tumbar a los que hacen fila
                        log_action("Orchestrator", "error",
                                   f"{type(e).__name__}: {str(e)[:160]}")
                        if _is_test_mode():
                            raise
    finally:
        with _PHONE_MUTEX:
            if not _PHONE_PENDING.get(phone):
                _PHONE_PENDING.pop(phone, None)
                _PHONE_REQUEUES.pop(phone, None)
        _release_memory()


def _orchestrate_one(message_data: dict):
    state     = load_state()
    from_number = message_data.get("from", "")
    from_name   = message_data.get("from_name", from_number)
    msg_type    = message_data.get("type", "text")

    log_action("Orchestrator", "received",
               f"from={from_name} type={msg_type} rss={_rss_mb()}MB")

    # Mirror inbound to the console bandeja (fire-and-forget, never blocks bot).
    if msg_type == "text":
        _inbound_text = message_data.get("text", {}).get("body", "")
        forward_to_console("inbound", from_number, from_name, _inbound_text)
    elif msg_type == "image":
        _img = message_data.get("image", {}) or {}
        forward_to_console(
            "inbound", from_number, from_name, "[imagen]", "image",
            wa_media_id=_img.get("id", ""),
            media_mime=_img.get("mime_type", "image/jpeg"),
            media_caption=_img.get("caption", ""),
        )
    elif msg_type == "audio":
        _aud = message_data.get("audio", {}) or {}
        forward_to_console(
            "inbound", from_number, from_name, "[audio]", "audio",
            wa_media_id=_aud.get("id", ""),
            media_mime=_aud.get("mime_type", "audio/ogg"),
        )
    elif msg_type == "document":
        _doc = message_data.get("document", {}) or {}
        forward_to_console(
            "inbound", from_number, from_name, "[documento]", "document",
            wa_media_id=_doc.get("id", ""),
            media_mime=_doc.get("mime_type", "application/pdf"),
            media_caption=_doc.get("filename", "") or _doc.get("caption", ""),
        )

    # If a human took over this conversation in the console, do NOT respond.
    if is_conversation_paused(from_number):
        log_action("Orchestrator", "skipped_bot_paused", from_number)
        return

    if fulfillment_agent(message_data, state):
        return

    if msg_type == "image":
        media_id  = message_data.get("image", {}).get("id", "")
        mime_type = message_data.get("image", {}).get("mime_type", "image/jpeg")
        vision_agent(from_number, from_name, media_id, mime_type, state)
        return

    # ─── INTERACTIVE (list-reply taps from confirmation prompt) ──────────────
    if msg_type == "interactive":
        interactive = message_data.get("interactive", {}) or {}
        if interactive.get("type") == "list_reply":
            list_reply = interactive.get("list_reply", {}) or {}
            row_id = list_reply.get("id", "")
            row_title = list_reply.get("title", "")
            log_action("Orchestrator", "list_reply_received", f"id={row_id}")
            _meta_check = get_conv_meta(state, from_number)
            if _meta_check.get("pending_confirmation"):
                confirmation_agent(from_number, from_name, row_title, state, list_reply_id=row_id)
            return
        # Other interactive types (button_reply etc.) — fall through silently for now
        return

    # ─── AUDIO (voice notes — transcribe via Whisper, route as text) ─────────
    if msg_type == "audio":
        if not (message_data.get("audio", {}) or {}).get("id", ""):
            return
        if not _audio_message_to_text(message_data):
            wa_send(
                from_number,
                "No pude entender la nota de voz 🎙️ ¿Podés escribirlo o reenviar el audio?",
            )
            return
        # Route the transcript as if it were a text message — fall through to
        # the text branch below.
        msg_type = "text"

    if msg_type == "text":
        text = message_data.get("text", {}).get("body", "")

        if re.fullmatch(r"[a-zA-Z]{2,5}\d{4,8}", text.strip()):
            log_action("Orchestrator", "skipped_zoho_code", text)
            return

        # v31.4: "cotización nueva de..." — resetea TODO el contexto pendiente
        # (producto enfocado, flete, modo costo, preguntas abiertas) para que
        # nada viejo contamine el pedido. Pedido de Daniel 04-nov.
        _m_reset = _NEW_QUOTE_RESET_RE.search(text)
        if _m_reset:
            _meta_reset = get_conv_meta(state, from_number)
            for _k in ("pending_quote", "pending_confirmation", "pending_unit_q",
                       "flete_ctx", "cost_mode_at", "last_cost_query"):
                _meta_reset.pop(_k, None)
            _meta_reset["agent_ctx_n"] = 0      # v32.4: el agente también en limpio
            _meta_reset.pop("agent_last_stored", None)
            save_state(state)
            text = _NEW_QUOTE_RESET_RE.sub("cotización", text, count=1).strip()
            log_action("Orchestrator", "quote_context_reset", text[:80])

        # v10b: if Daniel replies with a number (1-6) and there is a pending
        # MIG handoff, dispatch the answer to the customer and return.
        if _try_consume_mig_handoff(from_number, text, state):
            return

        # v30.3: FLETE Expreco — "agregar flete" a la cotización pendiente, y
        # preguntas de envío/flete respondidas determinísticamente ANTES de que
        # los flows pendientes (nombre de cliente, confirmación) se las traguen.
        # v30.9: consultas de COSTO (solo Daniel founder) — antes de todo
        # para que no caigan en el flow de cotización.
        if cost_agent(from_number, text, state):
            return

        # v31.7: "a la estimación que termina en 7125 agregale X" (trusted)
        if _try_estimate_edit_by_number(from_number, from_name, text, state):
            return

        if _try_add_flete_to_pending(from_number, text, state):
            return
        if flete_agent(from_number, text, state):
            return

        # v32.0: en los números de Daniel TODO lo demás (precios, cotizaciones,
        # correcciones, envíos) lo resuelve el agente con el cerebro grande.
        # Excepciones: correcciones sobre una cotización recién enviada (flujo
        # de confirmación) y un pedido del flujo anterior que quedó a medias.
        if AGENT_QUOTES_ENABLED and from_number in INTERNAL_AGENT_NUMBERS:
            _meta_i = get_conv_meta(state, from_number)
            for _k in ("pending_quote", "pending_unit_q"):
                _st = _meta_i.get(_k)
                if _st and not _state_is_fresh(_st, minutes=30):
                    _meta_i.pop(_k, None)
            _meta_i.pop("flete_ctx", None)   # el agente maneja el envío él mismo
            _legacy_open = _meta_i.get("pending_quote") or _meta_i.get("pending_unit_q")
            _pc_i = _meta_i.get("pending_confirmation")
            if _pc_i and (_confirmation_expired(_pc_i) or _explicit_new_quote_request(text)):
                _meta_i.pop("pending_confirmation", None)
                _pc_i = None
            save_state(state)
            if _pc_i:
                log_action("Orchestrator", "routed_pending_confirmation", from_number)
                confirmation_agent(
                    from_number, from_name, text, state,
                    on_ambiguous=lambda: internal_agent_respond(
                        from_number, from_name, text, state))
                return
            if not _legacy_open:
                internal_agent_respond(from_number, from_name, text, state)
                return

        # If a quote was just sent and is awaiting confirmation/correction by
        # the user, route there first — UNLESS the user is starting a brand new
        # cotización with an EXPLICIT trigger word (cotice / cotización / etc).
        # We do NOT abandon on quantity-only patterns ("el 6011 eran 800 lbs"),
        # because those are corrections to the existing cotización, not new quotes.
        _meta_check = get_conv_meta(state, from_number)
        _pc = _meta_check.get("pending_confirmation")
        if _pc and not _confirmation_expired(_pc) and not _explicit_new_quote_request(text):
            log_action("Orchestrator", "routed_pending_confirmation", from_number)
            confirmation_agent(from_number, from_name, text, state)
            return
        elif _pc and _explicit_new_quote_request(text):
            # User abandons the previous confirmation by starting a new quote
            _meta_check.pop("pending_confirmation", None)
            save_state(state)

        # If there's a pending quote awaiting customer-name confirmation,
        # route this message to quote_agent regardless of detect_quote_request.
        if _meta_check.get("pending_quote"):
            log_action("Orchestrator", "routed_pending_quote", from_number)
            quote_agent(from_number, from_name, text, state)
            return

        # v31.4: respuesta a una pregunta de unidad/tamaño de caja → de vuelta
        # a quote_agent, que la combina con el pedido original guardado.
        if _meta_check.get("pending_unit_q"):
            log_action("Orchestrator", "routed_pending_unit_q", from_number)
            quote_agent(from_number, from_name, text, state)
            return

        # v29.2 BUG FIX (jun-2026): si el último mensaje del bot fue una
        # pregunta de seguimiento (¿Cuántas unidades necesita? / ¿Desde qué
        # parte del país? / ¿Qué diámetro? / etc.), la respuesta corta del
        # cliente NO debe disparar una nueva cotización — es la respuesta a
        # esa pregunta. Daniel reportó caso real Erik Bonilla: bot pidió
        # cuántas unidades, cliente respondió "6 unidades", bot inició una
        # nueva cotización pidiendo productos (perdió el contexto).
        _history_for_context = state["conversations"].get(from_number, [])
        if _is_followup_to_bot_question(text, _history_for_context,
                                        internal=from_number in INTERNAL_AGENT_NUMBERS):
            log_action("Orchestrator", "skip_quote_followup", f"text='{text[:60]}'")
            # Caer al claude_respond normal (sales_agent), que tiene el
            # historial completo y puede responder en contexto.
        elif detect_quote_request(text):
            quote_agent(from_number, from_name, text, state)
            return

        photo_key = detect_photo_request(text)
        if photo_key:
            if "electrodo" in text.lower() or any(e in text.lower() for e in ["6010","6011","6013","7018","7024","tungsteno","inox"]):
                wa_send(from_number, f"Para fotos de electrodos puede comunicarse al {ELECTRODE_REDIRECT_PHONE} 📞")
                return
            photos_sent = send_product_photos(from_number, photo_key)
            photo_ctx = "\n\n[FOTOS_DISPONIBLES]" if photos_sent else "\n\n[FOTOS_NO_DISPONIBLES]"
            if from_number not in state["conversations"]:
                state["conversations"][from_number] = []
            meta = get_conv_meta(state, from_number)
            if from_name and from_name != from_number:
                meta["name"] = from_name
            meta["last_active"] = datetime.now().isoformat()
            meta["last_msg"] = text[:80]
            history = state["conversations"][from_number]
            _update_city_from_text(meta, text, history)
            city_ctx = _build_city_context(meta)
            zoho_ctx = zoho_inventory_context(text, history=history)
            mig_ctx = _build_mig_attended_context(meta)
            # v30 Nivel 2: prompt slim por turno
            base = _build_sumin_system(text, history)
            system_with_ctx = base + city_ctx + zoho_ctx + photo_ctx + mig_ctx
            response = claude_respond(system_with_ctx, history, text)
            if not meta.get("ciudad") and bot_asked_city(response):
                meta["city_asked"] = True
            history.append({"role": "user", "content": text})
            history.append({"role": "assistant", "content": response})
            state["conversations"][from_number] = history[-20:]
            wa_send(from_number, response)
            log_action("SalesAgent", "photo_response", response[:100])
            save_state(state)
            return

        # v31.0: los números de Daniel hablan con el AGENTE interno (tool use);
        # todos los demás siguen con el pipeline de ventas probado.
        if from_number in INTERNAL_AGENT_NUMBERS:
            internal_agent_respond(from_number, from_name, text, state)
        else:
            sales_agent(from_number, from_name, text, state)
        return

    elif msg_type == "document":
        doc      = message_data.get("document", {})
        filename = doc.get("filename", "")
        sales_agent(from_number, from_name, f"[Documento adjunto: {filename}]", state)
        return

    else:
        log_action("Orchestrator", "skipped", f"unsupported type: {msg_type}")


# ─── v32.5: LÍNEA DE LEADS — WhatsApp de Daniel 3334-0477 (coexistencia) ─────
# Pedido de Daniel (15-dic): que el bot le quite carga al 3334-0477. Si un
# cliente le escribe ahí y Daniel NO le contesta desde su app en LEADS_WAIT_MIN
# minutos, el bot lo atiende igual que en el 88402536 (precios de lo que hay en
# Zoho) y, en consumibles MIG/plasma/TIG, junta marca, modelo, número de parte,
# fotos, cantidad y ciudad para que Daniel pida la cotización. En cuanto Daniel
# escribe en ese chat desde su app (Meta manda el 'eco'), el bot se retira de
# esa conversación por LEADS_HUMAN_HOLD_HOURS horas.
LEADS_WAIT_MIN = float(os.environ.get("LEADS_WAIT_MIN", "5"))
LEADS_HUMAN_HOLD_HOURS = float(os.environ.get("LEADS_HUMAN_HOLD_HOURS", "12"))
LEADS_SUMMARY_IDLE_MIN = float(os.environ.get("LEADS_SUMMARY_IDLE_MIN", "8"))
LEADS_NOTIFY_PHONE = os.environ.get("LEADS_NOTIFY_PHONE", "50497041381")

LEADS_LINE_PROMPT = """

━━━ ESTÁS CONTESTANDO EN EL WHATSAPP PERSONAL DE DANIEL (3334-0477) ━━━
Este cliente le escribió a Daniel y él todavía no ha podido contestar. Vos lo
atendés mientras tanto, con las mismas reglas de siempre (precios de lo que hay
en catálogo, estilo de Daniel). En tu PRIMER mensaje de esta conversación decí
que sos el asistente de Daniel en SUMIN y que él lo revisa en cuanto pueda.
CONSUMIBLES MIG, PLASMA y TIG (boquillas/tips, difusores, toberas, electrodos y
boquillas de plasma, escudos, swirl rings, antorchas, liners, collets): NO des
precio ni inventes número de parte. Tu trabajo es dejarle a Daniel TODO lo
necesario para pedir la cotización, preguntando de a una o dos cosas por
mensaje:
  • marca y modelo de la máquina y de la antorcha (ej. Hypertherm Powermax 45,
    Tweco #4, Bernard Q300) y el amperaje con que trabaja;
  • número de parte si lo tiene, o una FOTO clara de la pieza y de la placa de
    la máquina/antorcha;
  • cantidad de cada pieza y ciudad.
Cuando ya tengas eso, decile que Daniel le confirma precio y disponibilidad.
"""


def _leads_conv(phone: str) -> dict:
    return _leads_db()["conv"].setdefault(phone, {})


def _iso_age_min(iso: str) -> float | None:
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 60
    except Exception:
        return None


_LEADS_QUEUE: dict = {}       # phone → [mensajes esperando que Daniel conteste]
_LEADS_TIMERS: dict = {}      # phone → threading.Timer (espera de LEADS_WAIT_MIN)
_LEADS_SUM_TIMERS: dict = {}  # phone → threading.Timer (resumen para Daniel)


def leads_mark_human(customer: str, echo: dict | None = None) -> None:
    """Daniel le escribió a `customer` desde su app (eco de coexistencia)."""
    customer = re.sub(r"\D", "", customer or "")
    if not customer:
        return
    with _LEADS_LOCK:
        db = _leads_db()
        if echo and echo.get("id") and echo.get("id") in db["sent_ids"]:
            return    # eco de un mensaje que mandó el bot, no de Daniel
        c = _leads_conv(customer)
        c["human_at"] = datetime.now().isoformat()
        queued = _LEADS_QUEUE.pop(customer, [])
        t = _LEADS_TIMERS.pop(customer, None)
        st = _LEADS_SUM_TIMERS.pop(customer, None)
        _leads_save()
    for tm in (t, st):
        if tm:
            tm.cancel()
    log_action("Leads", "daniel_contesto",
               f"{customer} (en espera: {len(queued)} msg) — el bot se retira")
    # Lo que Daniel escribió entra al historial para que, si el bot vuelve a
    # entrar más tarde, sepa lo que ya se habló.
    body = ((echo or {}).get("text") or {}).get("body", "")
    if body:
        try:
            state = load_state()
            hist = state.setdefault("conversations", {}).setdefault(customer, [])
            hist.append({"role": "assistant", "content": f"[Daniel desde su app]: {body}"})
            state["conversations"][customer] = hist[-20:]
            save_state(state)
        except Exception as e:
            log_action("Leads", "echo_history_error", str(e)[:120])


def _leads_bot_engaged(c: dict) -> bool:
    bot_at, human_at = c.get("bot_at", ""), c.get("human_at", "")
    if not bot_at or (human_at and human_at > bot_at):
        return False
    age = _iso_age_min(bot_at)
    return age is not None and age < LEADS_HUMAN_HOLD_HOURS * 60


def leads_inbound(msg: dict) -> None:
    """Mensaje de un cliente que entró por el 3334-0477."""
    phone = re.sub(r"\D", "", msg.get("from", "") or "")
    if not phone:
        return
    if phone in AUTHORIZED_NUMBERS:
        log_action("Leads", "ignorado_interno", phone)   # familia/equipo: no es lead
        return
    now = datetime.now().isoformat()
    with _LEADS_LOCK:
        db = _leads_db()
        db["line"][phone] = now
        c = _leads_conv(phone)
        c["last_customer_at"] = now
        c["name"] = msg.get("from_name") or c.get("name") or phone
        human_age = _iso_age_min(c.get("human_at", ""))
        if human_age is not None and human_age < LEADS_HUMAN_HOLD_HOURS * 60 \
                and not _leads_bot_engaged(c):
            _leads_save()
            log_action("Leads", "daniel_atendiendo",
                       f"{phone}: Daniel contestó hace {human_age:.0f} min — el bot no entra")
            return
        if _leads_bot_engaged(c):
            _leads_save()
            engaged = True
        else:
            engaged = False
            _LEADS_QUEUE.setdefault(phone, []).append(msg)
            if not c.get("waiting_since") or phone not in _LEADS_TIMERS:
                c["waiting_since"] = now
            if phone not in _LEADS_TIMERS:
                t = threading.Timer(LEADS_WAIT_MIN * 60, _leads_fire, args=[phone])
                t.daemon = True
                _LEADS_TIMERS[phone] = t
                t.start()
            _leads_save()
    if engaged:
        _leads_process(phone, [msg])
    else:
        log_action("Leads", "esperando_a_daniel",
                   f"{phone}: {LEADS_WAIT_MIN:g} min para que conteste desde su app")


def _leads_fire(phone: str) -> None:
    """Pasaron LEADS_WAIT_MIN minutos: si Daniel no contestó, entra el bot."""
    with _LEADS_LOCK:
        _LEADS_TIMERS.pop(phone, None)
        msgs = _LEADS_QUEUE.pop(phone, [])
        c = _leads_conv(phone)
        since = c.pop("waiting_since", "")
        if not msgs:
            _leads_save()
            return
        if c.get("human_at", "") and c["human_at"] >= since:
            _leads_save()
            return
        c["bot_at"] = datetime.now().isoformat()
        _leads_save()
    first = next(((m.get("text") or {}).get("body", "") for m in msgs
                  if m.get("type") == "text"), "") or f"[{msgs[0].get('type', 'mensaje')}]"
    try:
        wa_send(LEADS_NOTIFY_PHONE,
                f"📥 Lead sin contestar en tu 3334-0477: {c.get('name') or phone} "
                f"(+{phone}).\nEscribió: \"{first[:200]}\"\n"
                f"Lo atiendo yo. Si le escribís desde tu app, me retiro de ese chat.")
    except Exception as e:
        log_action("Leads", "notify_error", str(e)[:120])
    log_action("Leads", "bot_entra", f"{phone}: {len(msgs)} msg sin respuesta de Daniel")
    _leads_process(phone, msgs)


def _leads_merge_texts(msgs: list) -> list:
    out, run = [], []

    def _flush():
        if len(run) == 1:
            out.append(run[0])
        elif run:
            m = dict(run[0])
            m["text"] = {"body": "\n".join((x.get("text") or {}).get("body", "") for x in run)}
            out.append(m)
        run.clear()

    for m in msgs:
        if m.get("type") == "text" and (m.get("text") or {}).get("body", "").strip():
            run.append(m)
        else:
            _flush()
            out.append(m)
    _flush()
    return out


def _leads_process(phone: str, msgs: list) -> None:
    """Procesa mensajes del lead con el flujo normal de clientes, por la línea 2."""
    prev = getattr(_LINE_TLS, "line", None)
    _LINE_TLS.line = "leads"
    try:
        for m in _leads_merge_texts(msgs):
            with _LEADS_LOCK:
                c = _leads_conv(phone)
                if c.get("human_at", "") > c.get("bot_at", "~"):
                    log_action("Leads", "corte_daniel_entro", phone)
                    return
            m["_line"] = "leads"
            orchestrate(m)
    finally:
        _LINE_TLS.line = prev
    _leads_schedule_summary(phone)


def _leads_schedule_summary(phone: str) -> None:
    with _LEADS_LOCK:
        old = _LEADS_SUM_TIMERS.pop(phone, None)
        if old:
            old.cancel()
        t = threading.Timer(LEADS_SUMMARY_IDLE_MIN * 60, _leads_send_summary, args=[phone])
        t.daemon = True
        _LEADS_SUM_TIMERS[phone] = t
        t.start()


def _leads_send_summary(phone: str) -> None:
    """El lead dejó de escribir: resumen para Daniel con lo que hace falta para
    cotizar (o para pedirle la cotización al proveedor)."""
    with _LEADS_LOCK:
        _LEADS_SUM_TIMERS.pop(phone, None)
        c = _leads_conv(phone)
        if c.get("human_at", "") > c.get("bot_at", "~"):
            return
        last_sum = c.get("summary_at", "")
        if last_sum and last_sum >= c.get("last_customer_at", ""):
            return     # nada nuevo desde el último resumen
    try:
        state = load_state()
        hist = state.get("conversations", {}).get(phone, [])[-20:]
    except Exception:
        hist = []
    if not hist:
        return
    convo = "\n".join(f"{'Cliente' if h.get('role') == 'user' else 'SUMIN'}: "
                      f"{str(h.get('content', ''))[:400]}" for h in hist)
    prompt = ("Resumí para Daniel (dueño de SUMIN) este chat de un lead que atendió el "
              "bot en su WhatsApp. Máximo 8 líneas, sin saludo. Incluí: qué necesita "
              "(producto, marca y modelo de máquina/antorcha, amperaje, número de parte, "
              "si mandó foto), cantidades, ciudad, si ya se le dio precio y cuál, y QUÉ "
              "FALTA para cotizar. Si es consumible MIG/plasma/TIG, cerrá con una línea "
              "'Para pedir cotización: …' con los datos tal cual para el proveedor.\n\n"
              + convo)
    text = ""
    for model in _brain_chain([SALES_BRAIN_MODEL, SALES_BRAIN_FALLBACK_MODEL]):
        try:
            msg = _brain_call(model, system="Sos asistente interno de SUMIN.",
                              messages=[{"role": "user", "content": prompt}],
                              effort="low")
            text = _first_text(msg)
            break
        except Exception as e:
            _brain_mark_failed(model, e)
    if not text:
        return
    with _LEADS_LOCK:
        c = _leads_conv(phone)
        c["summary_at"] = datetime.now().isoformat()
        name = c.get("name") or phone
        _leads_save()
    wa_send(LEADS_NOTIFY_PHONE, f"📋 Lead {name} (+{phone}) — 3334-0477\n{text}")
    log_action("Leads", "resumen_enviado", phone)


def _route_webhook_change(change: dict, background_tasks) -> None:
    field = change.get("field") or "messages"
    value = change.get("value") or {}
    pnid = str((value.get("metadata") or {}).get("phone_number_id") or "")
    contacts = value.get("contacts", []) or []
    name_map = {c.get("wa_id", ""): (c.get("profile") or {}).get("name", "")
                for c in contacts}
    if LEADS_PHONE_NUMBER_ID and pnid == LEADS_PHONE_NUMBER_ID:
        if field == "smb_message_echoes":
            for echo in value.get("message_echoes", []) or []:
                leads_mark_human(echo.get("to", ""), echo)
        elif field == "messages":
            for msg in value.get("messages", []) or []:
                msg["from_name"] = name_map.get(msg.get("from", ""), "") or msg.get("from", "")
                background_tasks.add_task(leads_inbound, msg)
        return
    for msg in value.get("messages", []) or []:
        msg["from_name"] = name_map.get(msg.get("from", ""), "") or msg.get("from", "")
        if LEADS_PHONE_NUMBER_ID:
            # escribió al bot: sus respuestas vuelven a salir por el 88402536
            frm = re.sub(r"\D", "", msg.get("from", "") or "")
            with _LEADS_LOCK:
                if _leads_db()["line"].pop(frm, None):
                    _leads_save()
        background_tasks.add_task(orchestrate, msg)

# ─── WEBHOOK ENDPOINTS ───────────────────────────────────────────────────────
@app.get("/webhook")
async def verify_webhook(request: Request):
    params    = dict(request.query_params)
    mode      = params.get("hub.mode")
    token     = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        log_action("Webhook", "verified", "OK")
        return PlainTextResponse(challenge)
    return Response(status_code=403)

@app.post("/webhook")
async def receive_webhook(request: Request, background_tasks: BackgroundTasks):
    body = await request.json()
    # v32.5: todas las entradas/cambios (antes solo el primero) y dos líneas.
    for entry in (body.get("entry") or []) if isinstance(body, dict) else []:
        for change in entry.get("changes") or []:
            try:
                _route_webhook_change(change, background_tasks)
            except Exception as e:
                log_action("Webhook", "route_error", str(e)[:160])
    return {"status": "ok"}

# ─── DASHBOARD ───────────────────────────────────────────────────────────────
def _fmt_dashboard_time(iso: str) -> str:
    if not iso:
        return ""
    try:
        d = datetime.fromisoformat(iso)
        now = datetime.now()
        if (now - d).days == 0:
            return d.strftime("%H:%M")
        return d.strftime("%d/%m")
    except:
        return iso[11:16]

@app.get("/dashboard")
async def dashboard():
    try:
        with open(LOG_FILE) as f: logs = json.load(f)
    except:
        logs = []
    try:
        with open(STATE_FILE) as f: state = json.load(f)
    except:
        state = {"orders": [], "conversations": {}, "conv_meta": {}}

    conversations = state.get("conversations", {})
    conv_meta     = state.get("conv_meta", {})

    sorted_phones = sorted(
        conversations.keys(),
        key=lambda p: conv_meta.get(p, {}).get("last_active", ""),
        reverse=True
    )

    contacts_html = ""
    for phone in sorted_phones:
        msgs  = conversations.get(phone, [])
        meta  = conv_meta.get(phone, {})
        name  = html_lib.escape(meta.get("name", phone))
        last  = _fmt_dashboard_time(meta.get("last_active", ""))
        preview_raw = ""
        if msgs:
            last_msg = msgs[-1]
            prefix = "🤖 " if last_msg["role"] == "assistant" else "👤 "
            preview_raw = prefix + last_msg["content"][:55]
        preview = html_lib.escape(preview_raw)
        raw_name = meta.get("name", phone)
        parts = raw_name.split()
        initials = (parts[0][0] + (parts[1][0] if len(parts) > 1 else "")).upper()
        phone_id = phone.replace("+","").replace(" ","")
        contacts_html += f"""<div class='ci' id='c{phone_id}' onclick='show("{phone}")'>
  <div class='av'>{initials}</div>
  <div class='ci-info'>
    <div class='ci-name'>{name}</div>
    <div class='ci-prev'>{preview}</div>
  </div>
  <div class='ci-time'>{last}</div>
</div>"""

    log_colors = {"SalesAgent":"#25d366","VisionAgent":"#2196F3","PaymentAgent":"#FF9800",
                  "FulfillmentAgent":"#9C27B0","Orchestrator":"#607D8B","WA_SEND":"#00BCD4",
                  "ZohoAPI":"#ff7043","PhotoAgent":"#ab47bc","Webhook":"#795548","QuoteAgent":"#ffca28"}
    logs_html = ""
    for entry in reversed(logs[-80:]):
        color = log_colors.get(entry["agent"], "#999")
        logs_html += (f"<div class='lr'>"
                      f"<span class='lt'>{entry['timestamp'][11:19]}</span>"
                      f"<span class='lb' style='background:{color}'>{html_lib.escape(entry['agent'])}</span>"
                      f"<span class='la'>{html_lib.escape(entry['action'])}</span>"
                      f"<span class='ld'>{html_lib.escape(entry['detail'][:90])}</span>"
                      f"</div>")

    conv_json = json.dumps(conversations, ensure_ascii=False)
    meta_json = json.dumps(conv_meta,     ensure_ascii=False)
    n_convs   = len(sorted_phones)
    n_orders  = len(state.get("orders", []))
    ts        = datetime.now().strftime("%H:%M:%S")

    return Response(media_type="text/html", content=f"""<!DOCTYPE html>
<html><head><meta charset='utf-8'><title>SUMIN Bot</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,Segoe UI,sans-serif;background:#111b21;color:#e9edef;height:100vh;display:flex;flex-direction:column;overflow:hidden}}
#hdr{{background:#202c33;padding:10px 20px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #2a3942;flex-shrink:0}}
#hdr h1{{font-size:17px;color:#00a884;font-weight:700}}
.hstats{{display:flex;gap:18px;font-size:13px;color:#8696a0}}
#main{{display:flex;flex:1;overflow:hidden}}
#sidebar{{width:360px;min-width:260px;background:#111b21;border-right:1px solid #2a3942;display:flex;flex-direction:column;overflow:hidden}}
#sb-hdr{{background:#202c33;padding:12px 16px;font-size:12px;color:#8696a0;font-weight:600;text-transform:uppercase;letter-spacing:.5px;border-bottom:1px solid #2a3942}}
#contact-list{{flex:1;overflow-y:auto}}
.ci{{display:flex;align-items:center;padding:11px 16px;cursor:pointer;border-bottom:1px solid #1f2c34;transition:background .12s}}
.ci:hover,.ci.active{{background:#2a3942}}
.av{{width:46px;height:46px;border-radius:50%;background:#00a884;display:flex;align-items:center;justify-content:center;font-size:16px;font-weight:700;color:#fff;flex-shrink:0;margin-right:12px}}
.ci-info{{flex:1;min-width:0}}
.ci-name{{font-size:15px;font-weight:500;color:#e9edef;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.ci-prev{{font-size:13px;color:#8696a0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}}
.ci-time{{font-size:11px;color:#8696a0;flex-shrink:0;margin-left:8px}}
#chat{{flex:1;display:flex;flex-direction:column;background:#0b141a;overflow:hidden}}
#chat-hdr{{background:#202c33;padding:11px 18px;display:flex;align-items:center;border-bottom:1px solid #2a3942;flex-shrink:0;min-height:62px}}
#chat-hdr .av2{{width:40px;height:40px;border-radius:50%;background:#00a884;display:flex;align-items:center;justify-content:center;font-size:15px;font-weight:700;color:#fff;margin-right:12px;flex-shrink:0}}
#ch-name{{font-size:15px;font-weight:600;color:#e9edef}}
#ch-phone{{font-size:12px;color:#8696a0}}
#msgs{{flex:1;overflow-y:auto;padding:14px 18px;display:flex;flex-direction:column;gap:3px}}
.msg{{max-width:68%;padding:7px 11px 7px 11px;border-radius:8px;font-size:14px;line-height:1.5;word-wrap:break-word;white-space:pre-wrap}}
.msg.u{{background:#005c4b;align-self:flex-end;border-radius:8px 8px 2px 8px;color:#e9edef}}
.msg.b{{background:#202c33;align-self:flex-start;border-radius:8px 8px 8px 2px;color:#e9edef}}
.msg .rl{{font-size:10px;margin-bottom:3px;opacity:.65}}
.msg.u .rl{{text-align:right;color:#a8d5c2}}
.msg.b .rl{{color:#8696a0}}
#empty{{display:flex;align-items:center;justify-content:center;flex:1;flex-direction:column;gap:12px;color:#8696a0;font-size:14px}}
#log-bar{{background:#202c33;padding:8px 16px;cursor:pointer;color:#8696a0;font-size:12px;text-align:center;border-top:1px solid #2a3942;flex-shrink:0}}
#log-bar:hover{{color:#e9edef}}
#log-panel{{background:#111b21;overflow:hidden;max-height:0;transition:max-height .3s;flex-shrink:0}}
#log-panel.open{{max-height:180px;overflow-y:auto}}
.lr{{display:flex;gap:8px;padding:4px 14px;border-bottom:1px solid #1a2530;font-size:12px;align-items:center}}
.lt{{color:#8696a0;flex-shrink:0;width:56px}}
.lb{{padding:1px 6px;border-radius:8px;font-size:11px;color:#fff;flex-shrink:0}}
.la{{color:#e9edef;flex-shrink:0;min-width:90px}}
.ld{{color:#8696a0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}}
::-webkit-scrollbar{{width:5px}}::-webkit-scrollbar-thumb{{background:#374045;border-radius:3px}}
</style></head>
<body>
<div id='hdr'>
  <h1>⚡ SUMIN Bot</h1>
  <div class='hstats'>
    <span>💬 {n_convs} chats</span>
    <span>📦 {n_orders} órdenes</span>
    <span style='opacity:.5'>{ts}</span>
  </div>
</div>
<div id='main'>
  <aside id='sidebar'>
    <div id='sb-hdr'>Conversaciones — {n_convs}</div>
    <div id='contact-list'>{"" if contacts_html else "<div style='padding:24px;color:#8696a0;font-size:14px'>Sin conversaciones aún</div>"}{contacts_html}</div>
  </aside>
  <section id='chat'>
    <div id='chat-hdr'>
      <div id='ch-av' class='av2' style='display:none'></div>
      <div><div id='ch-name' style='color:#8696a0;font-size:14px'>Selecciona una conversación →</div><div id='ch-phone'></div></div>
    </div>
    <div id='msgs'><div id='empty'><span style='font-size:48px'>💬</span><span>Selecciona un contacto para ver la conversación</span></div></div>
  </section>
</div>
<div id='log-bar' onclick="document.getElementById('log-panel').classList.toggle('open')">📋 Log de sistema (clic para expandir)</div>
<div id='log-panel'>{logs_html or "<div style='padding:12px;color:#8696a0'>Sin actividad</div>"}</div>
<script>
const C={{conversations_json}};
const M={{meta_json}};
let cur=null;
function ini(s){{let p=s.split(' ');return(p[0][0]+(p[1]?p[1][0]:'')).toUpperCase()}}
function show(phone){{
  cur=phone;
  const msgs=C[phone]||[];
  const meta=M[phone]||{{}};
  const name=meta.name||phone;
  document.getElementById('ch-av').style.display='flex';
  document.getElementById('ch-av').textContent=ini(name);
  document.getElementById('ch-name').textContent=name;
  document.getElementById('ch-name').style.color='#e9edef';
  document.getElementById('ch-phone').textContent=phone;
  const box=document.getElementById('msgs');
  box.innerHTML='';
  for(const m of msgs){{
    const d=document.createElement('div');
    d.className='msg '+(m.role==='user'?'u':'b');
    const rl=document.createElement('div');rl.className='rl';
    rl.textContent=m.role==='user'?'Cliente':'SUMIN Bot';
    d.appendChild(rl);
    const t=document.createElement('div');t.textContent=m.content;
    d.appendChild(t);box.appendChild(d);
  }}
  box.scrollTop=box.scrollHeight;
  document.querySelectorAll('.ci').forEach(e=>e.classList.remove('active'));
  const pid=phone.replace(/\\+/g,'').replace(/ /g,'');
  document.getElementById('c'+pid)?.classList.add('active');
}}
const phones=Object.keys(C);
if(phones.length>0)setTimeout(()=>show(phones[0]),50);
setTimeout(()=>{{const u=new URL(location.href);if(cur)u.searchParams.set('sel',cur);location.href=u;}},30000);
const sel=new URLSearchParams(location.search).get('sel');
if(sel&&C[sel])setTimeout(()=>show(sel),60);
</script>
</body></html>""".replace("{conversations_json}", conv_json).replace("{meta_json}", meta_json))

@app.get("/zoho-auth")
async def zoho_auth():
    """Redirect to Zoho OAuth authorizing items + contacts + estimates."""
    scope = "ZohoBooks.items.READ,ZohoBooks.contacts.CREATE,ZohoBooks.contacts.READ,ZohoBooks.estimates.CREATE,ZohoBooks.estimates.READ"
    url = (
        f"https://accounts.zoho.com/oauth/v2/auth"
        f"?scope={scope}"
        f"&client_id={ZOHO_CLIENT_ID}"
        f"&response_type=code"
        f"&redirect_uri={ZOHO_REDIRECT_URI}"
        f"&access_type=offline"
        f"&prompt=consent"
    )
    return Response(
        content=f'<html><body><h2>Autorizar Zoho Books</h2>'
                f'<p><a href="{url}" style="font-size:20px">👉 Haz clic aquí para autorizar</a></p>'
                f'<p>Se pedirán permisos para: items (leer), contactos (leer/crear), cotizaciones (leer/crear).</p></body></html>',
        media_type="text/html"
    )

@app.get("/zoho-callback")
async def zoho_callback(request: Request):
    code = dict(request.query_params).get("code", "")
    if not code:
        return Response("<html><body><h2>❌ No se recibió código de autorización.</h2></body></html>",
                        media_type="text/html", status_code=400)
    try:
        r = httpx.post(
            "https://accounts.zoho.com/oauth/v2/token",
            data={
                "code":          code,
                "client_id":     ZOHO_CLIENT_ID,
                "client_secret": ZOHO_CLIENT_SECRET,
                "redirect_uri":  ZOHO_REDIRECT_URI,
                "grant_type":    "authorization_code",
            },
            timeout=15,
        )
        data = r.json()
        refresh = data.get("refresh_token", "")
        if refresh:
            log_action("ZohoAPI", "oauth_success", "Refresh token obtained")
            return Response(
                content=f"""<html><body style='font-family:sans-serif;padding:30px'>
                <h2>✅ ¡Autorización exitosa!</h2>
                <p><b>Refresh Token:</b></p>
                <textarea rows="3" cols="90" style="font-size:13px">{refresh}</textarea>
                <br><br>
                <p>📋 Agrega este valor en Render como variable de entorno:</p>
                <code style="background:#eee;padding:5px">ZOHO_REFRESH_TOKEN = {refresh}</code>
                <br><br><p style="color:green">El bot ahora puede consultar inventario, crear contactos y generar cotizaciones en Zoho Books.</p>
                </body></html>""",
                media_type="text/html"
            )
        log_action("ZohoAPI", "oauth_error", str(data))
        return Response(f"<html><body><h2>❌ Error: {data}</h2></body></html>",
                        media_type="text/html", status_code=400)
    except Exception as e:
        return Response(f"<html><body><h2>❌ Error: {e}</h2></body></html>",
                        media_type="text/html", status_code=500)

@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now().isoformat(),
            "rss_mb": _rss_mb(),
            "cache_docs": (len(_INV_CACHE["details"]) + len(_BILL_CACHE["details"])
                           + len(_PO_CACHE["details"]))}


# ─── DEBUG TEST ENDPOINT (v28) ───────────────────────────────────────────────
# Lets you run the bot pipeline without sending real WhatsApp messages.
# Auth: requires X-Debug-Token header matching DEBUG_TOKEN env var.
# Body: {"phone": "504XXXXXXXX", "text": "...", "reset_state": false,
#        "msg_type": "text" (or "image"), "media_id": "...", "sleep": false}
# Returns: {"replies": [{"to": "...", "text": "..."}, ...]}
# Each customer query → list of replies the bot would have sent.
#
# Usage example:
#   curl -X POST https://sumin-wa-bot.onrender.com/debug/chat \
#     -H "X-Debug-Token: $DEBUG_TOKEN" \
#     -H "Content-Type: application/json" \
#     -d '{"phone": "test-001", "text": "alambre 0.035 11 lbs"}'
@app.post("/debug/chat")
async def debug_chat(request: Request):
    """Run the bot pipeline on a single message WITHOUT calling WhatsApp API."""
    debug_token = os.environ.get("DEBUG_TOKEN")
    if not debug_token:
        return Response(status_code=503, content="DEBUG_TOKEN not configured on server")
    if request.headers.get("x-debug-token") != debug_token:
        return Response(status_code=401, content="bad token")

    body = await request.json()
    phone = body.get("phone", "test-debug-001")
    text  = body.get("text", "")
    reset = bool(body.get("reset_state", False))
    msg_type = body.get("msg_type", "text")
    sleep_first = bool(body.get("sleep", False))

    # Reset state for this phone if requested (clean conversation context)
    if reset:
        state = load_state()
        if "conversations" in state and phone in state["conversations"]:
            del state["conversations"][phone]
        if "_meta" in state and phone in state["_meta"]:
            del state["_meta"][phone]
        save_state(state)

    # Build message_data shape matching what /webhook receives
    message_data = {
        "from": phone,
        "from_name": body.get("name", phone),
        "type": msg_type,
        "id": body.get("id", f"debug-{int(time.time()*1000)}"),
    }
    if msg_type == "text":
        message_data["text"] = {"body": text}
    elif msg_type == "image":
        message_data["image"] = {
            "id": body.get("media_id", ""),
            "mime_type": body.get("mime_type", "image/jpeg"),
        }

    # Enter test mode: capture wa_send instead of calling WhatsApp.
    # v30.2: "model" en el body → override del cerebro (backtesting);
    # _TEST_STATE.estimates captura los line_items de cotizaciones dry-run.
    _TEST_STATE.capture = []
    _TEST_STATE.estimates = []
    _TEST_STATE.model_override = (body.get("model") or "").strip() or None
    try:
        # Patch the 10-second sleep at start of orchestrate (only if sleep_first=False)
        # by monkey-patching time.sleep just for this call
        try:
            if not sleep_first:
                real_sleep = time.sleep
                time.sleep = lambda *a, **k: None
                try:
                    orchestrate(message_data)
                finally:
                    time.sleep = real_sleep
            else:
                orchestrate(message_data)
        except Exception as exc:
            _TEST_STATE.capture.append({"to": phone, "text": f"[ERROR] {exc}"})
        captured = list(_TEST_STATE.capture)
        captured_estimates = list(_TEST_STATE.estimates)
    finally:
        _TEST_STATE.capture = None
        _TEST_STATE.estimates = None
        _TEST_STATE.model_override = None

    return {
        "phone": phone,
        "input": text,
        "model": (body.get("model") or "").strip() or SALES_BRAIN_MODEL,
        "replies": captured,
        "n_replies": len(captured),
        "estimates": captured_estimates,
    }


# Bulk variant: run a list of queries, optionally each with reset_state
@app.post("/debug/chat/bulk")
async def debug_chat_bulk(request: Request):
    debug_token = os.environ.get("DEBUG_TOKEN")
    if not debug_token:
        return Response(status_code=503, content="DEBUG_TOKEN not configured on server")
    if request.headers.get("x-debug-token") != debug_token:
        return Response(status_code=401, content="bad token")

    body = await request.json()
    queries = body.get("queries", [])
    if not isinstance(queries, list):
        return Response(status_code=400, content="queries must be a list")

    results = []
    real_sleep = time.sleep
    time.sleep = lambda *a, **k: None
    try:
        for q in queries:
            phone = q.get("phone", f"test-bulk-{q.get('id', 'auto')}")
            text  = q.get("text", "")
            reset = bool(q.get("reset_state", True))  # default reset=True for bulk
            if reset:
                state = load_state()
                if "conversations" in state and phone in state["conversations"]:
                    del state["conversations"][phone]
                if "_meta" in state and phone in state["_meta"]:
                    del state["_meta"][phone]
                save_state(state)

            message_data = {
                "from": phone, "from_name": q.get("name", phone),
                "type": "text", "text": {"body": text},
                "id": f"bulk-{q.get('id','x')}-{int(time.time()*1000)}",
            }
            model_override = (q.get("model") or body.get("model") or "").strip() or None
            _TEST_STATE.capture = []
            _TEST_STATE.estimates = []
            _TEST_STATE.model_override = model_override
            try:
                orchestrate(message_data)
                captured = list(_TEST_STATE.capture)
            except Exception as exc:
                captured = [{"to": phone, "text": f"[ERROR] {exc}"}]
            finally:
                captured_estimates = list(getattr(_TEST_STATE, "estimates", None) or [])
                _TEST_STATE.capture = None
                _TEST_STATE.estimates = None
                _TEST_STATE.model_override = None
            results.append({"id": q.get("id"), "phone": phone, "input": text,
                            "model": model_override or SALES_BRAIN_MODEL,
                            "replies": captured, "estimates": captured_estimates})
    finally:
        time.sleep = real_sleep

    return {"n_queries": len(queries), "results": results}


@app.get("/privacy")
async def privacy():
    return Response(content="""<!DOCTYPE html>
<html><head><meta charset='utf-8'><title>Politica de Privacidad</title>
<style>body{font-family:sans-serif;max-width:800px;margin:40px auto;padding:0 20px;color:#333;line-height:1.6}h1{color:#1a1a2e}</style>
</head><body>
<h1>Politica de Privacidad</h1>
<p><strong>Suministros Internacionales HN (SUMIN)</strong> - Abril 2026</p>
<p>Recopilamos el contenido de mensajes y número de teléfono únicamente para atender su solicitud comercial. No compartimos su información con terceros.</p>
<p>Contacto: <a href="mailto:danielprado@suminhn.com">danielprado@suminhn.com</a></p>
</body></html>""", media_type="text/html")
