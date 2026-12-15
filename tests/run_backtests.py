"""Backtests for the SUMIN bot.

Run with:  python tests/run_backtests.py

Strategy: most regressions Daniel has reported can be caught by exercising
PURE functions (regex, normalization, dictionary lookups) without hitting
Anthropic. The LLM-dependent paths are exercised with stubbed clients that
return canned JSON, so we validate the *plumbing* (parsing, fallbacks,
state mutation) — not the LLM itself.

Add a new case here for every bug Daniel reports. Then run before each
deploy:
    python tests/run_backtests.py
The script returns exit code 0 on full pass, 1 on any failure, and prints
a short summary.
"""
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

# Make sure we import the bot's main.py from the parent dir.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Avoid the bot trying to call real APIs at import time. Provide dummy env
# vars before importing main.
os.environ.setdefault("ANTHROPIC_API_KEY", "dummy")
os.environ.setdefault("WA_ACCESS_TOKEN", "dummy")
os.environ.setdefault("WA_PHONE_NUMBER_ID", "0")
os.environ.setdefault("WA_VERIFY_TOKEN", "dummy")
os.environ.setdefault("ZOHO_CLIENT_ID", "dummy")
os.environ.setdefault("ZOHO_CLIENT_SECRET", "dummy")
os.environ.setdefault("ZOHO_REFRESH_TOKEN", "dummy")
os.environ.setdefault("ZOHO_ORG_ID", "dummy")
os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("INTERNAL_API_TOKEN", "dummy")
os.environ.setdefault("CONSOLE_API_URL", "http://localhost")

import main  # noqa: E402


# ─── tiny harness ──────────────────────────────────────────────────────────
PASS, FAIL = "✅", "❌"
results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    results.append((label, ok, detail))
    sym = PASS if ok else FAIL
    print(f"{sym}  {label}" + (f"  — {detail}" if detail and not ok else ""))


def section(title: str) -> None:
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


# ─── 1. Pure regex / dict / heuristics ─────────────────────────────────────
section("1. Heurísticas puras (sin LLM)")

# 1.1 Confirm keyword word-boundary (the famous "tensile" → "si" bug).
check(
    "'tensile' NO es confirm (false positive del v15.2)",
    not main._is_confirm_message("tensile"),
)
check(
    "'sí' simple SÍ es confirm",
    main._is_confirm_message("sí"),
)
check(
    "'todo bien' SÍ es confirm",
    main._is_confirm_message("todo bien"),
)
check(
    "'cancelar' NO es confirm",
    not main._is_confirm_message("cancelar"),
)

# 1.2 mm → fracción (v17 normalization).
check(
    "'2.4 mm' → '3/32'",
    "3/32" in main._normalize_query_for_search("electrodo 7018 2.4 mm"),
)
check(
    "'8 mm' → '5/16'",
    "5/16" in main._normalize_query_for_search("varilla carbon 8 mm"),
)
check(
    "'1.8' (typo de 1/8) → '1/8'",
    "1/8" in main._normalize_query_for_search("50 lbs de 7018 1.8"),
)

# 1.3 Sinónimos.
check(
    "'manometro' (sin specs) → 'regulador'",
    "regulador" in main._normalize_query_for_search("manometro para acetileno").lower(),
)
check(
    "'manometro 0-30 1-1/2' (con specs) mantiene literal y agrega regulador",
    "manometro" in main._normalize_query_for_search("manometro 0-30 1-1/2 PSI").lower()
    and "regulador" in main._normalize_query_for_search("manometro 0-30 1-1/2 PSI").lower(),
)
check(
    "'carbon' → 'arcair' (sinónimo)",
    "arcair" in main._normalize_query_for_search("varilla carbon 8 mm").lower(),
)
check(
    "'vidrio' → agrega 'careta' (v20)",
    "careta" in main._normalize_query_for_search("vidrio #12").lower(),
)

# 1.4 Detección de aclaración técnica vs nombre de cliente (v20.1).
check(
    "'son boquillas de corte' detectado como aclaración",
    main._looks_like_product_clarification("son boquillas de corte"),
)
check(
    "'es para soldar' detectado como aclaración",
    main._looks_like_product_clarification("es para soldar"),
)
check(
    "'1-101- de acetileno' detectado como aclaración",
    main._looks_like_product_clarification("1-101- de acetileno"),
)
check(
    "'Aceites y Derivados' NO es aclaración (es nombre)",
    not main._looks_like_product_clarification("Aceites y Derivados"),
)
check(
    "'Azucarera del Norte' NO es aclaración (es nombre)",
    not main._looks_like_product_clarification("Azucarera del Norte"),
)
# v25: bug del 11-may-26 — "de 33 libras es el producto" se aceptó como nombre.
# El regex original solo aceptaba "\d+\s*lb" (sin la s) y no tenía "producto"
# ni "rollo" / "microalambre" como triggers. Fix verificado abajo.
check(
    "v25: 'de 33 libras es el producto' detectado como aclaración (no nombre)",
    main._looks_like_product_clarification("de 33 libras es el producto"),
)
check(
    "v25: '33 lbs' detectado como aclaración",
    main._looks_like_product_clarification("33 lbs"),
)
check(
    "v25: 'er70s-6 de 33 lbs' (correction-style reply) detectado como aclaración",
    main._looks_like_product_clarification("er70s-6 de 33 lbs"),
)
check(
    "v25: 'rollo de microalambre' detectado como aclaración",
    main._looks_like_product_clarification("rollo de microalambre"),
)
# v25: regresión guard — nombres reales con números o sufijos S.A. que NO
# deben pasar como aclaración aunque tengan algún token sospechoso.
check(
    "v25: 'Constructora García S.A.' NO es aclaración (regression guard)",
    not main._looks_like_product_clarification("Constructora García S.A."),
)

# v25: weight canonicalization in query normalizer. Customers write the rollo
# weight in many shapes; we canonicalize to "<N> lbs" before tokenization so
# the prefilter substring-matches against Zoho's "33 LBS" names.
check(
    "v25: '33LB' → '33 lbs' (canonicalizado)",
    "33 lbs" in main._normalize_query_for_search("rollo microalambre 33LB er70s-6"),
)
check(
    "v25: '33 libras' → '33 lbs' (canonicalizado)",
    "33 lbs" in main._normalize_query_for_search("33 libras de microalambre"),
)
check(
    "v25: '11 LBS' (ya correcto) se mantiene como '11 lbs'",
    "11 lbs" in main._normalize_query_for_search("11 LBS rollo"),
)
# Guard: no canonicalizar palabras que NO son unidad (ej. "33lbX" donde sigue
# una letra) — el regex tiene \b al final.
check(
    "v25: '33lbX' (no es unidad) NO se canonicaliza",
    "33lbX" in main._normalize_query_for_search("33lbX no es peso"),
)
# v25.2: bug del 11-may-26 (parte 2) — el matcher devolvió NINGUNO para
# "MICROALAMBRE 33 LB" porque el catálogo lo tiene como "MICROALAMBRE
# COBRIZADO ER70S-6 ... 33 LBS". Verificamos que el sinónimo está agregado
# para que el prefilter incluya el variant correcto.
_norm = main._normalize_query_for_search("rollo microalambre 0.035 33LB er70s-6")
check(
    "v25.2: 'microalambre' expande sinónimo 'cobrizado' para matchear catálogo",
    "cobrizado" in _norm.lower(),
)
check(
    "v25.2: 'microalambre' expande sinónimo 'cobriz' (variant 0.045 33 LBS)",
    "cobriz" in _norm.lower(),
)
# Regression guard: si el query NO tiene "microalambre", NO agregamos cobrizado.
check(
    "v25.2: query sin microalambre NO agrega cobrizado",
    "cobrizado" not in main._normalize_query_for_search("electrodo 6011 1/8").lower(),
)

# 1.5 Hint extraction.
check(
    "'son de corte' → 'para oxicorte'",
    main._extract_clarification_hint("son boquillas de corte") == "para oxicorte",
)
check(
    "'para soldar' → 'para soldar'",
    main._extract_clarification_hint("son boquillas para soldar") == "para soldar",
)

# 1.6 MIG handoff regex (v22).
re_match = main._MIG_HANDOFF_REPLY_RE.match("1")
check("MIG handoff: '1' parsea OK", re_match and re_match.group(1) == "1")
re_match = main._MIG_HANDOFF_REPLY_RE.match("2: le aclaramos que tenemos en stock")
check(
    "MIG handoff: '2: nota' parsea con extra",
    re_match
    and re_match.group(1) == "2"
    and "le aclaramos" in (re_match.group(2) or ""),
)
re_match = main._MIG_HANDOFF_REPLY_RE.match("hola buenos días")
# This DOES match because "hola" doesn't start with a digit, but our string
# starts with 'h'. So we expect None.
check(
    "MIG handoff: texto sin número inicial NO parsea",
    re_match is None,
)

# 1.7 Trusted numbers.
check(
    "Daniel (50497041381) es trusted",
    main.is_trusted_number("50497041381"),
)
check(
    "Cliente random no es trusted",
    not main.is_trusted_number("50412345678"),
)


# ─── 2. _looks_like_mig_consumable ─────────────────────────────────────────
section("2. Detección de consumibles MIG")

check(
    "'difusor para antorcha MIG' detectado",
    main._looks_like_mig_consumable("difusor para antorcha MIG"),
)
check(
    "'gas diffuser' detectado",
    main._looks_like_mig_consumable("gas diffuser de bronce"),
)
check(
    "'electrodo 6011' NO es consumible MIG",
    not main._looks_like_mig_consumable("electrodo 6011 de 1/8"),
)


# ─── 3. extract_items_for_quote (con LLM mockeado) ─────────────────────────
section("3. extract_items_for_quote (Anthropic mockeado)")


def fake_anthropic_response(json_payload: dict) -> MagicMock:
    """Build a mock that mimics the Anthropic SDK response shape."""
    mock = MagicMock()
    mock.content = [MagicMock(text=json.dumps(json_payload))]
    return mock


# 3.1 Simulamos audio con 4 items — confirma que el bot devuelve los 4.
fake_4items = {
    "items": [
        {"product": "electrodo 6011 1/8", "quantity": 100, "unit": "LB"},
        {"product": "electrodo 7018 1/8", "quantity": 50, "unit": "LB"},
        {"product": "electrodo 309-16 3/32", "quantity": 10, "unit": "LB"},
        {"product": "boquilla #2 victor para corte", "quantity": 5, "unit": "UND"},
    ],
    "customer_name": "",
}
main.claude.messages.create = MagicMock(return_value=fake_anthropic_response(fake_4items))
items, name = main.extract_items_for_quote("audio largo con 4 items", [])
check(
    f"4 items pedidos → 4 items extraídos (got {len(items)})",
    len(items) == 4,
)
check(
    "El último item NO se perdió (boquilla #2)",
    any("boquilla" in (it.get("product") or "").lower() for it in items),
)

# 3.2 LB inferido para electrodos sin unit.
fake_no_unit = {
    "items": [
        {"product": "electrodo 6011 1/8", "quantity": 100, "unit": ""},
    ],
    "customer_name": "",
}
main.claude.messages.create = MagicMock(return_value=fake_anthropic_response(fake_no_unit))
items, _ = main.extract_items_for_quote("100 de 6011 1/8", [])
check(
    "Electrodo sin unit explícita → backfill a LB",
    items and items[0].get("unit") == "LB",
)

# 3.3 Tungsteno sin unit → UND.
fake_tig = {
    "items": [
        {"product": "tungsteno cerio 3/32", "quantity": 10, "unit": ""},
    ],
    "customer_name": "",
}
main.claude.messages.create = MagicMock(return_value=fake_anthropic_response(fake_tig))
items, _ = main.extract_items_for_quote("10 tungsteno cerio 3/32", [])
check(
    "Tungsteno sin unit → backfill a UND",
    items and items[0].get("unit") == "UND",
)


# ─── 4. _quantity_question_for_product ─────────────────────────────────────
section("4. Decisión LB vs UND para electrodos")

q = main._quantity_question_for_product("electrodo 6011 1/8")
check("6011 → pregunta libras", "libra" in q.lower())

q = main._quantity_question_for_product("tungsteno wt-20 3/32")
check("Tungsteno → pregunta unidades (no libras)", "unidad" in q.lower())

q = main._quantity_question_for_product("INCONEL NiCrFe-3 1/8")
check("INCONEL → pregunta libras", "libra" in q.lower())


# ─── 5. Flete Expreco (v30.3 — puro, usa data/expreco_rates.json real) ──────
section("5. Flete Expreco")

q = main._detect_flete_query("que vale envío a márcala la paz 8 libras")
check("'envío a márcala la paz 8 libras' → destino MARCALA",
      q and q["row"] and q["row"]["destino"] == "MARCALA")
check("  peso detectado = 8 lbs", q and q["peso_lbs"] == 8)
check("  origen default = SPS", q and q["origen"] == "SAN PEDRO SULA")
if q and q["row"]:
    calc = main.calcular_flete(q["row"], q["peso_lbs"])
    check("  total = 188.10 + 3×2.25 = L194.85", abs(calc["total"] - 194.85) < 0.01,
          f"got {calc['total']}")

q = main._detect_flete_query("cuanto cuesta el envio a tela 50 lbs")
check("'envio a tela 50 lbs' → TELA, total L145.37",
      q and q["row"] and q["row"]["destino"] == "TELA"
      and abs(main.calcular_flete(q["row"], q["peso_lbs"])["total"] - 145.37) < 0.01)

q = main._detect_flete_query("flete a santiago tela de una caja")
check("'santiago tela' le gana a 'tela' (substring más largo) y es tarifa fija",
      q and q["row"] and q["row"]["destino"] == "SANTIAGO TELA"
      and q["row"]["tipo"] == 3
      and abs(main.calcular_flete(q["row"], None)["total"] - 273.93) < 0.01)

q = main._detect_flete_query("envío a tegucigalpa 8 libras")
check("'envío a tegucigalpa' → destino TGU con ORIGEN SPS (no confundir)",
      q and q["row"] and q["row"]["destino"] == "TEGUCIGALPA"
      and q["origen"] == "SAN PEDRO SULA"
      and abs(main.calcular_flete(q["row"], q["peso_lbs"])["total"] - (94.07 + 3 * 1.14)) < 0.01)

q = main._detect_flete_query("envío a choloma 10 kg")
check("kg → lbs: 10 kg ≈ 22 lbs para el cálculo", q and abs(q["peso_lbs"] - 22.0) < 0.1)

q = main._detect_flete_query("envío a marcala")
check("sin peso → total None (pregunta cuántas libras)",
      q and q["row"] and main.calcular_flete(q["row"], None)["total"] is None)

check("sin keyword de envío NO dispara ('tienen electrodo en marcala')",
      main._detect_flete_query("tienen electrodo en marcala") is None)
check("'hola buen dia' NO dispara", main._detect_flete_query("hola buen dia") is None)
check("'quiero una cotización de 6011' NO dispara",
      main._detect_flete_query("quiero una cotización de 6011") is None)
check("keyword sin destino conocido NO dispara ('me hacen envíos?')",
      main._detect_flete_query("me hacen envíos?") is None)

check("'agregar flete' matchea el regex de agregar",
      bool(main._ADD_FLETE_RE.search("agregar flete")) and
      bool(main._ADD_FLETE_RE.search("agregue el flete a la cotización")) and
      not main._ADD_FLETE_RE.search("cuanto vale el flete"))

check("modo asistente: trusted tiene módulo, cliente no",
      "ASISTENTE INTERNO" in main._build_internal_assistant_context("50497041381")
      and main._build_internal_assistant_context("50412345678") == "")


# ─── 6. Peso de presentación — constraint duro (v30.4, caso EST-007072) ────
section("6. Peso de presentación (v30.4)")

_cat_2lb  = {"item_name": 'MICROALAMBRE E71T-GS 0.030" 2 LBS A.A.', "sku": "MA-2", "rate": 298.13}
_cat_10lb = {"item_name": 'MICROALAMBRE E71T-GS 0.030"(0.8mm) 10 LBS', "sku": "MA-10", "rate": 1045.44}
_cat_elec = {"item_name": "ELECTRODO 6011 1/8 A.A.", "sku": "E-6011", "rate": 45.0}
_focused = [_cat_10lb, _cat_2lb, _cat_elec]

# Caso real EST-007072: pidió 2 lbs, Haiku devolvió 10 LBS → swap al de 2 LBS
got = main._enforce_weight_match("microalambre e71t-gs 0.030 2 lbs", _cat_10lb, _focused)
check("EST-007072: pidió 2 lbs + matcher devolvió 10 LBS → swap a 2 LBS",
      got is _cat_2lb, f"got {got and got.get('sku')}")

# Peso coincide → no tocar
got = main._enforce_weight_match("microalambre 0.030 10 lbs", _cat_10lb, _focused)
check("peso coincide (10 lbs) → se mantiene", got is _cat_10lb)

# Pidió peso que no existe (5 lbs) y el elegido tiene otro → NINGUNO (preguntar)
got = main._enforce_weight_match("rollo e71t-gs 0.030 5 lbs", _cat_10lb, [_cat_10lb, _cat_elec])
check("peso inexistente (5 lbs) sin variante correcta → None (pregunta)", got is None)

# Electrodo por libra: '50 lbs de 6011' — el 50 es CANTIDAD, no presentación → no tocar
got = main._enforce_weight_match("electrodo 6011 1/8 50 lbs", _cat_elec, _focused)
check("electrodo '50 lbs de 6011' (cantidad, no rollo) → se mantiene", got is _cat_elec)

# Query sin peso → no aplica
got = main._enforce_weight_match("microalambre e71t-gs 0.030", _cat_10lb, _focused)
check("query sin peso → se mantiene", got is _cat_10lb)

# Rollo sin peso en nombre del elegido pero query pide 2 lbs → swap en contexto rollo
_cat_noweight = {"item_name": "MICROALAMBRE E71T-GS 0.030", "sku": "MA-X", "rate": 500.0}
got = main._enforce_weight_match("rollo microalambre 0.030 2 lbs", _cat_noweight, _focused)
check("elegido sin peso en nombre + contexto rollo → swap al de 2 LBS", got is _cat_2lb)


# ─── 7. Flete + cotización combinados (v30.5) ───────────────────────────────
section("7. Flete dentro de cotización (v30.5)")

# El bug del 02-nov: "cotizame 1 lb de E308-16 3/32 y una caja de 10 lbs de
# 6011 1/8 con envío hacia Morazán" — flete_agent se tragaba el turno.
_txt = "cotizame una libra de e308-16 3/32 y una caja de 10 libras de 6011 1/8 con envío hacia morazan"
check("mensaje items+envío ES quote request (no debe interceptarse)",
      main.detect_quote_request(_txt))
_state = {"conversations": {}, "_meta": {}}
main._TEST_STATE.capture = []
_res = main.flete_agent("50499999999", _txt, _state)
_meta = main.get_conv_meta(_state, "50499999999")
check("flete_agent devuelve False (pasa el turno al quote flow)", _res is False)
check("  y guarda flete_ctx con destino MORAZAN",
      (_meta.get("flete_ctx") or {}).get("destino") == "MORAZAN")
check("  sin mandar ningún mensaje", len(main._TEST_STATE.capture) == 0)
main._TEST_STATE.capture = None

check("_expreco_rate_for SPS→MORAZAN existe",
      main._expreco_rate_for("SAN PEDRO SULA", "MORAZAN") is not None)

# Peso estimado del pedido
_lis = [
    {"name": "ELECTRODO E308L-16 3/32 A.A.", "quantity": 1, "rate": 300, "unit": "LB"},
    {"name": "ELECTRODO 6011 1/8 A.A.", "quantity": 10, "rate": 51.75, "unit": "LB"},
]
check("peso pedido: 1 LB + 10 LB = 11 lbs",
      abs(main._estimate_order_weight_lbs(_lis) - 11.0) < 0.01)
_lis2 = [
    {"name": 'MICROALAMBRE E71T-GS 0.030" 2 LBS A.A.', "quantity": 8, "rate": 298, "unit": "UND"},
    {"name": "TOBERA MILLER ML-N-M1200C A.A.", "quantity": 2, "rate": 310, "unit": "UND"},
]
check("peso pedido: 8 rollos × 2 LBS (peso en nombre) + accesorios = 16 lbs",
      abs(main._estimate_order_weight_lbs(_lis2) - 16.0) < 0.01)

# flete SOLO (sin items) sigue respondiendo directo
main._TEST_STATE.capture = []
_res = main.flete_agent("50499999998", "que vale el envío a morazan 10 libras", _state)
check("flete solo (sin cotización) sigue respondiendo directo",
      _res is True and len(main._TEST_STATE.capture) == 1
      and "Morazan" in main._TEST_STATE.capture[0]["text"])
main._TEST_STATE.capture = None


# ─── 8. Contexto Zoho multi-producto (v30.7, caso tungstenos 1/8 y 3/32) ───
section("8. Contexto Zoho multi-producto (v30.7)")

_fake_catalog = [
    {"item_name": "ELECTRODO PARA TIG TUNGSTENO DE 1/8 (CERIO 2%) GRIS",
     "sku": "6030002", "rate": 280, "unit": "UND", "stock_on_hand": 544},
    {"item_name": "ELECTRODO PARA TIG TUNGSTENO DE 3/32 (CERIO 2%) GRIS",
     "sku": "6030005", "rate": 170, "unit": "UND", "stock_on_hand": 433},
    {"item_name": "CARETA BASICA", "sku": "CB1", "rate": 550, "unit": "UND",
     "stock_on_hand": 10},
]
_orig_fetch, _orig_match = main.fetch_zoho_catalog, main.match_product_to_catalog
main.fetch_zoho_catalog = lambda: _fake_catalog
main.match_product_to_catalog = lambda q, c, requested_unit="": None  # Haiku dice NINGUNO
try:
    ctx = main.zoho_inventory_context("que vale el tungsteno de 1/8 y de 3/32")
    check("matcher=NINGUNO pero el contexto trae los candidatos con precio",
          "TUNGSTENO DE 1/8" in ctx and "TUNGSTENO DE 3/32" in ctx)
    check("  con precio ISV calculado (280→322, 170→195.50)",
          "322" in ctx and "195.50" in ctx)
    check("  y NO dice 'No se encontró' (el cerebro tiene datos)",
          "No se encontró" not in ctx)
    # con match único, la tabla igual acompaña
    main.match_product_to_catalog = lambda q, c, requested_unit="": _fake_catalog[0]
    ctx2 = main.zoho_inventory_context("tungsteno 1/8")
    check("con match único: dato real + tabla de candidatos",
          "Producto encontrado" in ctx2 and "CANDIDATOS DEL CATÁLOGO" in ctx2)
finally:
    main.fetch_zoho_catalog, main.match_product_to_catalog = _orig_fetch, _orig_match


# ─── 9. Fracciones habladas (v30.8, notas de voz) ──────────────────────────
section("9. Fracciones habladas (v30.8)")

check("'tungsteno de un octavo' → 1/8",
      "1/8" in main._normalize_query_for_search("tungsteno de un octavo"))
check("'la variedad tungsteno de un 16' → 1/16",
      "1/16" in main._normalize_query_for_search("la variedad tungsteno de un 16"))
check("'tres treinta y dos' → 3/32",
      "3/32" in main._normalize_query_for_search("tungsteno de tres treinta y dos"))
check("'cinco treinta y dos' → 5/32",
      "5/32" in main._normalize_query_for_search("electrodo 7018 de cinco treinta y dos"))
check("'tres octavos' → 3/8 (no 1/8)",
      "3/8" in main._normalize_query_for_search("varilla de tres octavos")
      and "1/8" not in main._normalize_query_for_search("varilla de tres octavos"))
check("'un dieciseisavo' → 1/16",
      "1/16" in main._normalize_query_for_search("er4043 de un dieciseisavo"))
# Guard: '16' suelto (cantidad) NO se convierte
check("'quiero 16 libras' NO se vuelve fracción",
      "1/16" not in main._normalize_query_for_search("quiero 16 libras de 6011"))

# El caso completo del 02-nov: prefilter con fake catalog de tungstenos
_tung_cat = [
    {"item_name": "ELECTRODO PARA TIG TUNGSTENO DE 1/8 (CERIO 2%) GRIS", "sku": "a", "rate": 280, "unit": "UND", "stock_on_hand": 544},
    {"item_name": "ELECTRODO PARA TIG TUNGSTENO DE 3/32 (CERIO 2%) GRIS", "sku": "b", "rate": 170, "unit": "UND", "stock_on_hand": 433},
    {"item_name": "ELECTRODO PARA TIG TUNGSTENO DE 1/16 (TORIO 2%) ROJO", "sku": "c", "rate": 75, "unit": "UND", "stock_on_hand": 424},
]
_q = main._normalize_query_for_search(
    "que vale la variedad tungsteno de un octavo, la variedad tungsteno de 3.32 y la variedad tungsteno de un 16")
_top = main._prefilter_catalog(_q, _tung_cat, top_n=3)
check("transcript real 10:33 → los TRES diámetros en el prefilter",
      len(_top) == 3)


# ─── 10. Cost agent — solo Daniel founder (v30.9) ──────────────────────────
section("10. Cost agent (v30.9)")

_state_c = {"conversations": {}, "_meta": {}}
main._TEST_STATE.capture = []

# Gate de número: otro número con la palabra 'costo' NO dispara (ni toca red)
check("v32.5: número trusted NO autorizado (tablet Tegucigalpa) NO accede a costos",
      main.cost_agent("50431740168", "cual es el costo del e71t-gs 10 lbs", _state_c) is False)
check("cliente random NO accede a costos",
      main.cost_agent("50412345678", "costo del 6011", _state_c) is False)
check("Daniel SIN palabra de costo NO dispara (sigue flujo normal)",
      main.cost_agent("50497041381", "que vale el tungsteno 1/8", _state_c) is False)
check("keywords: 'a cuánto nos llegó' dispara el regex",
      bool(main._COST_KEYWORD_RE.search("a cuánto nos llegó el alambre")))
check("keywords: 'valoración' dispara",
      bool(main._COST_KEYWORD_RE.search("según la valoración de inventario")))

# Flujo completo con red mockeada
_orig = (main.fetch_zoho_catalog, main.match_product_to_catalog, main._item_purchase_history)
main.fetch_zoho_catalog = lambda: [{"item_id": "X1", "item_name": 'MICROALAMBRE E71T-GS 0.030" 10 LBS', "rate": 1045.44, "unit": "ROLLO", "stock_on_hand": 797}]
main.match_product_to_catalog = lambda q, c, requested_unit="": c[0]
main._item_purchase_history = lambda *a, **k: [
    {"date": "2026-09-14", "vendor": "Inwelt", "qty": 500, "rate": 27.8, "currency": "USD", "bill_number": "BILL-0012"},
    {"date": "2026-06-02", "vendor": "Inwelt", "qty": 300, "rate": 26.5, "currency": "USD", "bill_number": "BILL-0007"},
]
_orig_cost_summary = main._item_cost_summary
main._item_cost_summary = lambda item_id: (745.82, -43.0, -32070.34)
_orig_extract = main.extract_items_for_quote
main.extract_items_for_quote = lambda t, h: ([], "")  # fallback → query entera
try:
    ok = main.cost_agent("50497041381", "cual es el costo del alambre e71t-gs de 10 libras", _state_c)
    _msg = main._TEST_STATE.capture[-1]["text"] if main._TEST_STATE.capture else ""
    check("Daniel + 'costo' → responde", ok is True)
    check("  con las entradas del proveedor y moneda",
          "2026-09-14" in _msg and "27.80 dólares" in _msg and "BILL-0012" in _msg)
    check("  marcado como interno", "interno" in _msg)
    check("  con precio de venta y stock", "1,045.44" in _msg and "797" in _msg)
    check("  con costo promedio en libros (WAC) y alerta de stock negativo",
          "745.82 lempiras por unidad" in _msg and "stock negativo" in _msg)

    # v30.10: seguimiento corto en modo costo ('y el de 0.9 mm?')
    main._TEST_STATE.capture = []
    ok2 = main.cost_agent("50497041381", "y el de 0.9 mm?", _state_c)
    check("seguimiento 'y el de 0.9 mm?' sigue en modo costo", ok2 is True)
    _meta_c = main.get_conv_meta(_state_c, "50497041381")
    check("  query combinada con el producto anterior",
          "e71t-gs" in _meta_c.get("last_cost_query", "").lower()
          and "0.9" in _meta_c.get("last_cost_query", ""))

    # v30.10: multi-item ('la antorcha X y el maneral Y')
    _cat2 = [
        {"item_id": "A", "item_name": "ANTORCHA DE OXICORTE SAFECUT CA-460", "rate": 2800, "unit": "UND", "stock_on_hand": 5},
        {"item_id": "B", "item_name": "MANERAL DE OXICORTE SAFECUT WH450", "rate": 3200, "unit": "UND", "stock_on_hand": 3},
    ]
    main.fetch_zoho_catalog = lambda: _cat2
    main.extract_items_for_quote = lambda t, h: (
        [{"product": "antorcha oxicorte CA-460", "quantity": 1, "unit": ""},
         {"product": "maneral oxicorte safecut", "quantity": 1, "unit": ""}], "")
    main.match_product_to_catalog = lambda q, c, requested_unit="": (
        _cat2[0] if "460" in q else _cat2[1])
    main._item_purchase_history = lambda *a, **k: []
    main._item_po_history = lambda *a, **k: [
        {"date": "2026-05-12", "vendor": "SPEED PAN", "qty": 200, "rate": 14.2, "currency": "USD", "po_number": "OC-0050", "status": "facturada"}]
    main._TEST_STATE.capture = []
    ok3 = main.cost_agent("50497041381", "cual es el costo de la antorcha CA-460 y el maneral safecut", _state_c)
    _msg3 = main._TEST_STATE.capture[-1]["text"] if main._TEST_STATE.capture else ""
    check("multi-item: responde los DOS productos en un mensaje",
          ok3 is True and "CA-460" in _msg3 and "WH450" in _msg3)
finally:
    main.fetch_zoho_catalog, main.match_product_to_catalog, main._item_purchase_history = _orig
    main.extract_items_for_quote = _orig_extract
    main._item_cost_summary = _orig_cost_summary
    main._item_po_history = lambda *a, **k: []
    main._TEST_STATE.capture = None


# ─── 11. Tabla de costos por proveedor (v30.14) ─────────────────────────────
section("11. Tabla por proveedor (v30.14)")

_orig_vendors = main._fetch_vendors
main._fetch_vendors = lambda: [
    {"contact_id": "V1", "contact_name": "HANKOOK WELDTEK CO. LTD", "company_name": "HANKOOK WELDTEK CO. LTD"},
    {"contact_id": "V2", "contact_name": "NINGBO KIMPIN INDUSTRIAL PTE LTD", "company_name": ""},
]
try:
    vid, vname = main._match_vendor_in_text("costos de los microalambres que vienen de hankook")
    check("detecta HANKOOK en la frase", vid == "V1" and "HANKOOK" in vname)
    vid2, _ = main._match_vendor_in_text("cual es el costo del microalambre e71t-gs 10 lbs")
    check("sin proveedor mencionado → no dispara tabla", vid2 is None)
    vid3, _ = main._match_vendor_in_text("costos de kimpin")
    check("detecta KIMPIN", vid3 == "V2")
    # v30.16: proveedor de palabras cortas → match por frase completa
    main._fetch_vendors = lambda: [
        {"contact_id": "V3", "contact_name": "LIN AN DA YANG", "company_name": ""}]
    vid4, _ = main._match_vendor_in_text("costos de los microalambres lin an da yang")
    check("v30.16: detecta LIN AN DA YANG (frase completa, palabras cortas)",
          vid4 == "V3")
    vid5, _ = main._match_vendor_in_text("costo del microalambre e71t-gs 33 lbs")
    check("v30.16: sin mención de Lin An Da Yang → no matchea", vid5 is None)
finally:
    main._fetch_vendors = _orig_vendors


# ─── 12. Costo liquidado por factura (v30.15, caso HWT250512SU-1) ───────────
section("12. Costo liquidado (v30.15)")

# Caso real validado por Daniel: 160 rollos a 14.34 USD, subtotal 13,283.40,
# cargos asociados 1,605.26 USD, cambio ~25.68 → liquidado ≈ 412.5 L
_det = {
    "exchange_rate": 25.68, "sub_total": 13283.40, "currency_code": "USD",
    "landed_costs": [{"amount": 1104.99}, {"amount": 5.09},
                     {"amount": 136.54}, {"amount": 358.64}],
}
_li = {"rate": 14.34, "quantity": 160}
_lcy, _landed = main._bill_landed_unit(_det, _li)
check("al cambio sin cargos ≈ 368.25 L", _lcy is not None and abs(_lcy - 14.34 * 25.68) < 0.5)
check("liquidado ≈ 412.5 L (±3) — reproduce la valoración de Zoho",
      _landed is not None and abs(_landed - 412.54) < 3.0,
      f"got {_landed}")
# Sin cargos ni cambio → None
_lcy2, _landed2 = main._bill_landed_unit({"sub_total": 100}, {"rate": 10, "quantity": 5})
check("sin exchange_rate/cargos → sin estimación (no inventa)",
      _lcy2 is None and _landed2 is None)


# ─── 13. Agente interno (v31.0) ─────────────────────────────────────────────
section("13. Agente interno (v31.0)")

_AUTH6 = {"50497041381", "50433340477", "50431742019", "50431742116",
          "50499596061", "50431848009"}
check("v32.5: números del agente = los 6 autorizados por Daniel, nadie más",
      main.INTERNAL_AGENT_NUMBERS == _AUTH6 and main.AUTHORIZED_NUMBERS == _AUTH6)
check("v32.5: tablet de Tegucigalpa y clientes NO son autorizados",
      not main.is_authorized_number("50431740168")
      and not main.is_authorized_number("50412345678")
      and main.is_authorized_number("+504 3174-2019"))
_t_founder = {t["name"] for t in main._agent_tools_for("50497041381")}
_t_second  = {t["name"] for t in main._agent_tools_for("50433340477")}
check("founder tiene las 8 tools (incluye costos, ventas y las de cotización)",
      _t_founder == {"buscar_items", "crear_cotizacion", "cambiar_cliente_cotizacion",
                     "costo_item", "tabla_costos_proveedor", "calcular_flete_expreco",
                     "listar_clientes", "ventas_item"})
check("v32.5: segundo número y Eva tienen las mismas tools que el founder (con costos)",
      _t_second == _t_founder
      and {t["name"] for t in main._agent_tools_for("50431742019")} == _t_founder)
check("v32.5: un número NO autorizado no ve tools de costos/ventas",
      not ({t["name"] for t in main._agent_tools_for("50431740168")}
           & {"costo_item", "tabla_costos_proveedor", "ventas_item"}))
check("v32.5: dispatcher bloquea tool de costos desde número no autorizado",
      "exclusiva" in main._dispatch_agent_tool("costo_item", {"producto": "x"},
                                               "50431740168").get("error", ""))
check("dispatcher: tool desconocida → error controlado",
      "desconocida" in main._dispatch_agent_tool("nada", {}, "50497041381").get("error", ""))

# buscar_items con catálogo stub (sin red)
_orig_fetch2 = main.fetch_zoho_catalog
main.fetch_zoho_catalog = lambda: [
    {"item_id": "1", "item_name": "ELECTRODO 6011 1/8 A.A.", "sku": "E1",
     "unit": "LB", "rate": 45.0, "stock_on_hand": 100, "vendor_name": "INWELCO"}]
try:
    _r = main._tool_buscar_items({"query": "electrodo 6011 1/8"})
    check("buscar_items: nombre, precio con ISV y stock",
          _r["items"] and _r["items"][0]["precio_con_isv"] == 51.75
          and _r["items"][0]["stock"] == 100)
finally:
    main.fetch_zoho_catalog = _orig_fetch2

# flete tool reutiliza el tarifario real
_rf = main._tool_flete({"destino": "marcala", "peso_lbs": 8})
check("tool de flete: Marcala 8 lbs = 194.85 L",
      abs((_rf.get("total_L_antes_isv") or 0) - 194.85) < 0.01)


# ─── 14. Modo costos vs agente + diámetros (v31.2) ──────────────────────────
section("14. Cost followup vs ventas + variantes de diámetro (v31.2)")

# Bug real 02-nov 18:09: 'cuánto 8018 ha llevado azunosa este año?' (41 chars,
# con dígitos) caía como followup de costos y repetía la respuesta anterior.
check("followup: pregunta de ventas NO es followup de costo",
      not main._is_cost_followup("cuánto 8018 ha llevado azunosa este año?"))
check("followup: 'y el de 0.9 mm?' sí es followup",
      main._is_cost_followup("y el de 0.9 mm?"))
check("followup: 'el 0.045' sí es followup",
      main._is_cost_followup("el 0.045"))
check("followup: pregunta de flete NO es followup",
      not main._is_cost_followup("flete a morazán de 10 libras"))
check("followup: 'cotizame 5 libras' NO es followup",
      not main._is_cost_followup("cotizame 5 libras"))
check("followup: 'y la última compra del 0.030?' sí es followup",
      main._is_cost_followup("y la última compra del 0.030?"))

_cat_diam = [
    {"item_id": "a", "item_name": 'MICROALAMBRE ER70S-6 0.035" 11 LBS'},
    {"item_id": "b", "item_name": 'MICROALAMBRE ER70S-6 0.030" 11 LBS'},
    {"item_id": "c", "item_name": 'MICROALAMBRE ER70S-6 0.045" 33 LBS'},
    {"item_id": "d", "item_name": "ELECTRODO 6011 1/8 A.A."},
    {"item_id": "e", "item_name": "ELECTRODO 6011 3/32 A.A."},
]
_v = main._cost_diameter_variants("microalambre er70s-6 de 11 libras",
                                  _cat_diam[0], _cat_diam)
check("variantes: sin diámetro en consulta → los 2 de 11 LBS",
      len(_v) == 2 and {i["item_id"] for i in _v} == {"a", "b"})
check("variantes: el matcheado va primero", _v[0]["item_id"] == "a")
_v2 = main._cost_diameter_variants("er70s-6 0.035 de 11 libras",
                                   _cat_diam[0], _cat_diam)
check("variantes: con diámetro en consulta → solo el matcheado",
      len(_v2) == 1 and _v2[0]["item_id"] == "a")
_v3 = main._cost_diameter_variants("electrodo 6011 aa", _cat_diam[3], _cat_diam)
check("variantes: 6011 sin fracción → 1/8 y 3/32",
      len(_v3) == 2 and {i["item_id"] for i in _v3} == {"d", "e"})
_v4 = main._cost_diameter_variants("6011 de 1/8", _cat_diam[3], _cat_diam)
check("variantes: 6011 con fracción → solo uno", len(_v4) == 1)


# ─── 15. Cotización por ROLLO para microalambres (v31.3) ────────────────────
section("15. Línea en ROLLO para microalambres (v31.3)")

_orig_uom = main._item_unit_conversions
main._item_unit_conversions = lambda item_id: {
    "mw33": [{"target_unit": "ROLLO", "conversion_rate": 33,
              "unit_conversion_id": "UC33"}],
    "mw2":  [{"target_unit": "ROLLO", "conversion_rate": 2,
              "unit_conversion_id": "UC2"}],
    "mw_nc": [],
}.get(item_id, [])
try:
    _lis = main._rollify_line_items([
        {"item_id": "mw33", "name": 'MICROALAMBRE COBRIZ 0.045" ER70S-6 33 LBS.',
         "quantity": 66, "rate": 27.88, "unit": "LB"},
        {"item_id": "mw33", "name": 'MICROALAMBRE COBRIZ 0.045" ER70S-6 33 LBS.',
         "quantity": 40, "rate": 27.88, "unit": "LB"},
        {"item_id": "e1", "name": "ELECTRODO 6011 1/8 A.A.",
         "quantity": 33, "rate": 48.0, "unit": "LB"},
        {"item_id": "mw2", "name": 'MICROALAMBRE INOX 0.035" 2 LBS',
         "quantity": 16, "rate": 100.0, "unit": "LB"},
        {"item_id": "mw_nc", "name": "MICROALAMBRE X 33 LBS",
         "quantity": 33, "rate": 10.0, "unit": "LB"},
    ])
    check("rollify: 66 LB del rollo de 33 → 2 ROLLO @ 920.04",
          _lis[0]["quantity"] == 2 and _lis[0]["unit"] == "ROLLO"
          and abs(_lis[0]["rate"] - 920.04) < 0.01
          and _lis[0]["unit_conversion_id"] == "UC33")
    check("rollify: total se conserva (2×920.04 = 66×27.88)",
          abs(_lis[0]["quantity"] * _lis[0]["rate"] - 66 * 27.88) < 0.01)
    check("rollify: 40 LB no es múltiplo de 33 → queda en LB",
          _lis[1]["unit"] == "LB" and _lis[1]["quantity"] == 40)
    check("rollify: electrodo nunca se convierte",
          _lis[2]["unit"] == "LB" and _lis[2]["quantity"] == 33)
    check("rollify: 16 LB de rollos de 2 → 8 ROLLO @ 200",
          _lis[3]["quantity"] == 8 and abs(_lis[3]["rate"] - 200.0) < 0.01)
    check("rollify: sin conversión ROLLO en Zoho → queda en LB",
          _lis[4]["unit"] == "LB")
finally:
    main._item_unit_conversions = _orig_uom


# ─── 16. Contexto de cotización: unidad pendiente + reset (v31.4) ───────────
section("16. Pregunta de unidad + cotización nueva (v31.4)")

from datetime import datetime as _dt, timedelta as _td

# Caso real 04-nov: '4 cajas de 6011 a nombre de IMBA' → pregunta de unidad →
# 'si 40 libras seran en total' debe COMBINARSE con el pedido original.
_puq = {"request_text": "cotizacion 4 cajas de 6011 a nombre de industrias IMBA",
        "asked_at": _dt.now().isoformat()}
_merged = main._puq_merge_text(_puq, "si 40 libras seran en total")
check("puq: respuesta corta se combina con el pedido original",
      _merged == "cotizacion 4 cajas de 6011 a nombre de industrias IMBA "
                 "(si 40 libras seran en total)")
check("puq: pregunta vieja (>30 min) no se combina",
      main._puq_merge_text({"request_text": "x 6011",
                            "asked_at": (_dt.now() - _td(minutes=45)).isoformat()},
                           "40 libras") is None)
check("puq: una cotización nueva no se combina",
      main._puq_merge_text(_puq, "mejor cotizame 5 cajas de 7018") is None)

check("reset: 'cotización nueva de 4 cajas' dispara y deja trigger",
      main._NEW_QUOTE_RESET_RE.search("cotización nueva de 4 cajas de 6011")
      and main._NEW_QUOTE_RESET_RE.sub("cotización",
          "cotización nueva de 4 cajas de 6011", count=1)
          == "cotización de 4 cajas de 6011")
check("reset: 'nueva cotizacion' sin tilde también",
      bool(main._NEW_QUOTE_RESET_RE.search("nueva cotizacion para imba")))
check("reset: una cotización normal NO dispara",
      not main._NEW_QUOTE_RESET_RE.search("cotizacion 4 cajas de 6011"))

# Nombre explícito en el mensaje actual (regex del path trusted)
import re
_mn = re.search(r"a\s+nombre\s+de\s+(?!qui[eé]n)([^\n,;?(]{3,60})",
                "cotizacion 4 cajas de 6011 a nombre de industrias IMBA "
                "(si 40 libras seran en total)", re.IGNORECASE)
check("nombre explícito: captura 'industrias IMBA' y corta en el paréntesis",
      _mn and _mn.group(1).strip(" .") == "industrias IMBA")
check("nombre explícito: 'a nombre de quién' NO captura",
      not re.search(r"a\s+nombre\s+de\s+(?!qui[eé]n)([^\n,;?(]{3,60})",
                    "¿a nombre de quién la hago?", re.IGNORECASE))

# v31.6: respuesta corta a pregunta del agente vuelve al agente
_hist_puq = [{"role": "user", "content": "precio del er70s-6 0.035"},
             {"role": "assistant",
              "content": "*MICROALAMBRE ER70S-6 0.035*... ¿Cuál presentación necesitás?"}]
check("followup: 'de 33 libras' tras '¿cuál presentación?' SÍ es seguimiento",
      main._is_followup_to_bot_question("de 33 libras", _hist_puq))
_hist_libre = [{"role": "assistant",
                "content": "¿Querés que incluya también el de 11 lbs?"}]
check("followup interno: pregunta libre del agente + respuesta corta",
      main._is_followup_to_bot_question("si el de 33", _hist_libre, internal=True))
check("followup interno: 'cotizame 5 cajas de 7018' NO es seguimiento",
      not main._is_followup_to_bot_question("cotizame 5 cajas de 7018",
                                            _hist_libre, internal=True))
check("followup NO interno: pregunta libre no listada no captura",
      not main._is_followup_to_bot_question("si el de 33", _hist_libre))

# v31.5: reglas de marca en el prompt del agente interno
check("agente: regla de marcas (sin W.A. salvo pedido) está en el prompt",
      "W.A." in main._AGENT_SYSTEM and "UN SOLO precio" in main._AGENT_SYSTEM)
check("agente: regla de precios reenviables está en el prompt",
      "REENVIABLES" in main._AGENT_SYSTEM)


# ─── 17. Transcripciones + candado de cantidades + editar EST (v31.7) ───────
section("17. Limpieza de voz, cantidades y editar estimación (v31.7)")

# Casos REALES de los logs del 04-nov
_t1 = main._clean_transcript(
    "Hola, ocupo una cotización nueva de NI99, de 1,8, 44 libras, "
    "150 libras de 6011, 1,8, y 22 libras de 308, 116, de 1,16.")
check("transcript: fracciones con coma y 308,116 → 1/8, 308-16 (sin L), 1/16",
      "1/8" in _t1 and "308-16" in _t1 and "308L" not in _t1
      and "1/16" in _t1 and "1,8" not in _t1)
check("transcript: Crown Car 532 → Chrome Carb 5/32",
      main._clean_transcript("precio por libra del Crown Car 532?")
      == "precio por libra del Chrome Carb 5/32?")
check("transcript: Precio 309.80 → 309 1/8",
      main._clean_transcript("Precio 309.80") == "Precio 309 1/8")
check("transcript: ER70S-6 de 0.35 → 0.035",
      "0.035" in main._clean_transcript("el ER70S-6 de 0.35"))
check("transcript: 0,9 mm y 1,2 mm NO se tocan",
      main._clean_transcript("microalambre de 0,9 mm y de 1,2 mm")
      == "microalambre de 0,9 mm y de 1,2 mm")

_nums = main._explicit_qty_numbers(
    "ocupo 44 libras de NI99 1/8, 150 libras de 6011, dos rollos y son 48")
check("qty: números explícitos detectados (44, 150, 2, 48)",
      {44.0, 150.0, 2.0, 48.0} <= _nums)
check("qty: '1/8' no mete un 8 fantasma", 8.0 not in _nums)
check("qty: sin cantidad real → el 1 por defecto NO cuadra (pregunta)",
      not main._qty_matches_explicit(
          1, main._explicit_qty_numbers("cotizame electrodo 6011 de 1/8")))

# v31.9 — falsas alarmas reales de la semana 17–24 nov
check("qty v31.9: '4 chaquetas' / '1 chaqueta' cuentan sin unidad conocida",
      {4.0, 1.0} <= main._explicit_qty_numbers(
          "cotizarme 4 chaquetas talla M, 4 chaquetas talla L y 1 chaqueta talla XL"))
check("qty v31.9: 'un spray' cuenta como 1",
      1.0 in main._explicit_qty_numbers("cotizar un spray penetrante y un spray revelador"))
check("qty v31.9: E71T-1C / 308L-16 / 2x4 no meten números",
      main._explicit_qty_numbers("rollo E71T-1C, 308L-16, vidrio 2x4") == set())
_c = main._clean_transcript("cotizar 9 rollos de E71T-1C pleca 1M y también 250 libras "
                            "de 6011 de 1 1 8vo y 250 libras de 7018 de 1 1 8vo.")
check("transcript v31.9: '1 1 8vo' → 1/8 y 'pleca' → /",
      "6011 de 1/8" in _c and "7018 de 1/8" in _c and "E71T-1C/1M" in _c)
check("transcript v31.9: 'de 332' → 3/32, '1 octavo' → 1/8",
      main._clean_transcript("220 libras 308 de 332 y 7018 de 1 octavo")
      == "220 libras 308 de 3/32 y 7018 de 1/8")
check("transcript v31.9: robles→rollos, Tensil→Tensile, ER53-56→ER5356",
      main._clean_transcript("4 robles de Tensil y ER53-56")
      == "4 rollos de Tensile y ER5356")
_cat_t = [{"item_name": "CHAQUETA IGNIFUGA AMERICAN ALLOY TALLA-M", "item_id": "m"},
          {"item_name": "CHAQUETA IGNIFUGA AMERICAN ALLOY-L", "item_id": "l"},
          {"item_name": "CHAQUETA IGNIFUGA AMERICAN ALLOY TALLA XL", "item_id": "xl"}]
check("talla: pidió XL y el matcher dio M → swap a XL",
      main._enforce_talla("chaqueta talla XL", _cat_t[0], _cat_t)["item_id"] == "xl")
check("talla: pidió M y dio M → intacto",
      main._enforce_talla("chaqueta talla M", _cat_t[0], _cat_t)["item_id"] == "m")

# v31.8 — caso real 05-nov: 20 kg del correo de Azunosa → extractor 44.09 LB
_n_az = main._explicit_qty_numbers("cotice 20 kg de electrodo 6013 5/32, "
                                   "100 und de vidrios claros")
check("qty v31.8: 20 KG→44.09 LB se acepta (factor 2.20462)",
      main._qty_matches_explicit(44.0924, _n_az))
check("qty v31.8: 100 und directo se acepta",
      main._qty_matches_explicit(100, _n_az))
check("qty v31.8: 2 rollos → 66 lb se acepta (×33)",
      main._qty_matches_explicit(66, {2.0}))
check("qty v31.8: 84 LB vs {44,150,22} sigue preguntando",
      not main._qty_matches_explicit(84, {44.0, 150.0, 22.0}))

check("est-ref: 'termina en 7125' matchea",
      bool(main._EST_REF_RE.search("agregale a la que termina en 7125 20 libras")))
check("est-ref: 'estimacion 007119' matchea",
      bool(main._EST_REF_RE.search("a la estimacion 007119 quitale el flete")))
check("est-ref: 'cotizacion 100 libras de 6011' NO matchea",
      not main._EST_REF_RE.search("agregame a la cotizacion 100 libras de 6011"))
check("est-trigger: 'agregale' dispara, 'cuanto vale' no",
      bool(main._EST_EDIT_TRIGGER_RE.search("agregale 20 libras"))
      and not main._EST_EDIT_TRIGGER_RE.search("cuanto vale el 6011"))


# ─── 18. v32.0: cerebro nuevo, flete correcto y el agente cotiza ────────────
section("18. Cerebro Opus 5.5, flete y cotización por el agente (v32.0)")

from types import SimpleNamespace as _NS

# -- modelos y parámetros de thinking
check("modelos: 5.x y 4.7+ son adaptativos; 4.6 y Haiku 4.5 no",
      [main._is_adaptive_model(m) for m in
       ("claude-opus-5-5", "claude-fable-5-2", "claude-opus-4-7", "claude-opus-4-6",
        "claude-sonnet-4-6", "claude-haiku-4-5-20251001")]
      == [True, True, True, False, False, False])
_orig_create = main.claude.messages.create
_calls = []
def _rec_create(**kw):
    _calls.append(kw)
    return _NS(stop_reason="end_turn", content=[_NS(type="text", text="hola")])
main.claude.messages.create = _rec_create
try:
    main._brain_call("claude-opus-5-5", system="s", messages=[], effort="high")
    main._brain_call("claude-opus-4-6", system="s", messages=[], budget=4000)
    check("brain: Opus 5.5 va con thinking adaptativo + effort (nunca 'enabled')",
          _calls[0]["thinking"] == {"type": "adaptive"}
          and _calls[0]["output_config"] == {"effort": "high"}
          and _calls[0]["max_tokens"] >= 8000)
    check("brain: Opus 4.6 conserva thinking 'enabled' con budget",
          _calls[1]["thinking"] == {"type": "enabled", "budget_tokens": 4000}
          and "output_config" not in _calls[1])

    # respaldo: el modelo nuevo falla → cae al anterior y queda en enfriamiento
    main._MODEL_COOLDOWN.clear()
    _seen = []
    def _flaky(**kw):
        _seen.append(kw["model"])
        if kw["model"] == main.SALES_BRAIN_MODEL:
            raise RuntimeError("404 model not found")
        return _NS(stop_reason="end_turn", content=[_NS(type="thinking", thinking="x"),
                                                    _NS(type="text", text="respuesta ok")])
    main.claude.messages.create = _flaky
    _r = main.claude_respond("sys", [], "hola")
    check("brain: si Opus 5.5 falla, responde Opus 4.6 (sin dejar al cliente colgado)",
          _r == "respuesta ok"
          and _seen == [main.SALES_BRAIN_MODEL, main.SALES_BRAIN_FALLBACK_MODEL])
    _seen.clear()
    main.claude_respond("sys", [], "hola otra vez")
    check("brain: el modelo que falló queda en enfriamiento (no se reintenta cada mensaje)",
          _seen == [main.SALES_BRAIN_FALLBACK_MODEL])
finally:
    main.claude.messages.create = _orig_create
    main._MODEL_COOLDOWN.clear()

# -- candado de cantidades: el hueco 10 ÷ 10 = 1
check("qty v32: texto dice 10 libras y el extractor dio 1 → YA NO pasa",
      not main._qty_matches_explicit(1, main._explicit_qty_numbers(
          "cotizar 10 libras de 7018 de 1/8")))
check("qty v32: tampoco con 50, 33, 25, 11 o 2 libras",
      not any(main._qty_matches_explicit(1, {float(n)}) for n in (50, 33, 25, 11, 2)))
check("qty v32: 20 kg → 44.09 lb y 2 rollos → 66 lb siguen pasando",
      main._qty_matches_explicit(44.0924, {20.0}) and main._qty_matches_explicit(66, {2.0}))
_fx = main._fix_presentation_as_qty(
    {"product": "electrodo 7018 1/8 10 LBS", "quantity": 1, "unit": "CAJA"},
    "cotizar 10 libras de 7018 de 1/8")
check("qty v32: '10 libras de 7018' leído como 1 caja de 10 → 10 LB",
      _fx["quantity"] == 10.0 and _fx["unit"] == "LB"
      and _fx["product"] == "electrodo 7018 1/8")
_fx2 = main._fix_presentation_as_qty(
    {"product": "electrodo 7018 1/8 50 LBS", "quantity": 1, "unit": "CAJA"},
    "una caja de 50 libras de 7018 1/8")
check("qty v32: 'una caja de 50 libras' se queda como 1 caja",
      _fx2["quantity"] == 1 and _fx2["unit"] == "CAJA")
_fx3 = main._fix_presentation_as_qty(
    {"product": "E71T-GS 0.035 10 LBS", "quantity": 1, "unit": "ROLLO"},
    "e71t-gs 0.035 10 lbs")
check("qty v32: microalambre de 10 lbs sigue siendo 1 rollo",
      _fx3["quantity"] == 1 and _fx3["unit"] == "ROLLO"
      and main._implicit_one_presentation(
          _fx3, main._explicit_qty_numbers("e71t-gs 0.035 10 lbs")))

# -- item de flete y cotización creada por el agente
_CAT = [
    {"item_id": "f_cif", "item_name": "FLETE CIF PROVEEDOR", "unit": "", "rate": 0,
     "can_be_sold": False, "item_type": "purchases"},
    {"item_id": "f_merc", "item_name": "FLETE DE MERCADERIA", "unit": "UND", "rate": 100,
     "can_be_sold": True, "item_type": "sales"},
    {"item_id": "e7018", "item_name": "ELECTRODO 7018 DE 1/8 ESPECIAL A.A.", "unit": "LB",
     "rate": 39.0},
    {"item_id": "mw33", "item_name": 'MICROALAMBRE COBRIZ 0.045" ER70S-6 33 LBS.',
     "unit": "LB", "rate": 27.88},
    {"item_id": "tung", "item_name": "TUNGSTENO 2% TORIO 1/8", "unit": "UND", "rate": 280.0},
    {"item_id": "sinp", "item_name": "ELECTRODO SIN PRECIO 1/8", "unit": "LB", "rate": 0},
]
_orig = {k: getattr(main, k) for k in ("fetch_zoho_catalog", "zoho_create_estimate",
                                       "zoho_get_estimate_pdf", "_send_confirmation_prompt",
                                       "save_state", "match_product_to_catalog")}
_created = []
def _fake_create(customer_name, phone, line_items):
    _created.append({"customer": customer_name, "lines": [dict(li) for li in line_items]})
    return {"estimate_id": "E1", "estimate_number": "EST-TEST", "customer_id": "C1",
            "total": round(sum(li["quantity"] * li["rate"] for li in line_items) * 1.15, 2)}
main.fetch_zoho_catalog = lambda: _CAT
main.zoho_create_estimate = _fake_create
main.zoho_get_estimate_pdf = lambda est_id: None
main._send_confirmation_prompt = lambda *a, **k: None
main.save_state = lambda st: None
main.match_product_to_catalog = lambda q, cat, requested_unit="": _CAT[2]
main._TEST_STATE.capture = []
try:
    check("flete: el item es 'FLETE DE MERCADERIA', no 'FLETE CIF PROVEEDOR'",
          main._find_flete_zoho_item()["item_id"] == "f_merc")

    _st = {"orders": [], "conversations": {}, "conv_meta": {}}
    _ctx = {"from_number": "50433340477", "state": _st, "notes": [], "quote_sent": False}
    _out = main._tool_crear_cotizacion(
        {"cliente": "Taller Juan", "flete_destino": "Tela",
         "items": [{"item_id": "e7018", "cantidad": 10, "unidad": "LB"},
                   {"item_id": "mw33", "cantidad": 3, "unidad": "ROLLO"},
                   {"item_id": "tung", "cantidad": 4}]}, _ctx)
    _ls = _created[-1]["lines"] if _created else []
    check("agente cotiza: 10 libras quedan como 10 LB (no 1)",
          _out.get("ok") is True and _ls[0]["quantity"] == 10 and _ls[0]["unit"] == "LB")
    check("agente cotiza: 3 rollos de 33 lbs → 99 LB del item (Zoho lo muestra en ROLLO)",
          _ls[1]["quantity"] == 99 and _ls[1]["unit"] == "LB")
    check("agente cotiza: tungsteno por pieza, cantidad 4",
          _ls[2]["quantity"] == 4 and _ls[2]["unit"] == "UND")
    check("agente cotiza: 'con envío a Tela' agrega la línea FLETE DE MERCADERIA",
          _ls[-1]["item_id"] == "f_merc" and _ls[-1]["rate"] > 0
          and _out["flete"]["peso_lbs"] == 109)
    check("agente cotiza: cliente tal como lo dijo Daniel + cotización abierta a correcciones",
          _created[-1]["customer"] == "Taller Juan"
          and _st["conv_meta"]["50433340477"]["pending_confirmation"]["estimate_number"]
          == "EST-TEST")
    check("agente cotiza: no duplica en el mismo turno",
          "error" in main._tool_crear_cotizacion(
              {"cliente": "X", "items": [{"item_id": "e7018", "cantidad": 1}]}, _ctx))

    _n = len(_created)
    def _try(args):
        return main._tool_crear_cotizacion(
            args, {"from_number": "50433340477", "state": _st, "notes": [],
                   "quote_sent": False})
    check("agente cotiza: sin cliente → error (pregunta), no crea nada",
          "error" in _try({"cliente": "", "items": [{"item_id": "e7018", "cantidad": 5}]})
          and len(_created) == _n)
    check("agente cotiza: item_id inventado → error, no crea nada",
          "error" in _try({"cliente": "X", "items": [{"item_id": "nope", "cantidad": 5}]})
          and len(_created) == _n)
    check("agente cotiza: destino de flete desconocido → error visible, no crea nada",
          "error" in _try({"cliente": "X", "flete_destino": "Narnia del Norte",
                           "items": [{"item_id": "e7018", "cantidad": 5}]})
          and len(_created) == _n)
    check("agente cotiza: item sin precio → error, no entra a L0.00",
          "error" in _try({"cliente": "X", "items": [{"item_id": "sinp", "cantidad": 5}]})
          and len(_created) == _n)
    _kg = _try({"cliente": "Azunosa", "items": [{"item_id": "e7018", "cantidad": 20,
                                                 "unidad": "KG"}]})
    check("agente cotiza: 20 kilos se cotizan EN KG con el precio convertido",
          _kg.get("ok") and _created[-1]["lines"][0]["unit"] == "KG"
          and _created[-1]["lines"][0]["quantity"] == 20
          and abs(_created[-1]["lines"][0]["rate"] - 39.0 * 2.20462) < 0.01)

    _b = main._tool_buscar_items({"query": "electrodo 7018 1/8"})
    check("buscar_items: no ofrece items de compra y trae 'sugerido'",
          all(i["item_id"] != "f_cif" for i in _b["items"])
          and _b.get("sugerido", {}).get("item_id") == "e7018")

    # -- loop del agente: tool_use → resultado → respuesta final
    _script = [
        _NS(stop_reason="tool_use", content=[
            _NS(type="tool_use", id="t1", name="buscar_items",
                input={"query": "electrodo 7018 1/8"})]),
        _NS(stop_reason="tool_use", content=[
            _NS(type="tool_use", id="t2", name="crear_cotizacion",
                input={"cliente": "Ferretería Lempira",
                       "items": [{"item_id": "e7018", "cantidad": 10, "unidad": "LB"}]})]),
        _NS(stop_reason="end_turn", content=[_NS(type="text", text="Listo, EST-TEST.")]),
    ]
    _models_used = []
    def _scripted(**kw):
        _models_used.append(kw["model"])
        return _script.pop(0)
    main.claude.messages.create = _scripted
    main._MODEL_COOLDOWN.clear()
    main._TEST_STATE.capture = []
    _st2 = {"orders": [], "conversations": {"50433340477": [
        {"role": "assistant", "content": "viejo"}, {"role": "user", "content": ""}]},
        "conv_meta": {}}
    main.internal_agent_respond("50433340477", "DP",
                                "cotizar 10 libras de 7018 de un octavo a nombre de "
                                "Ferretería Lempira", _st2)
    _texts = [m["text"] for m in main._TEST_STATE.capture]
    check("agente: de 'cotizar 10 libras…' sale la cotización con 10 LB",
          _created[-1]["customer"] == "Ferretería Lempira"
          and _created[-1]["lines"][0]["quantity"] == 10)
    check("agente: manda resumen de la cotización y cierra con una línea",
          any("Cotización #EST-TEST" in t for t in _texts)
          and _texts[-1] == "Listo, EST-TEST.")
    check("agente: usa el modelo configurado (Opus 5.5 por defecto)",
          set(_models_used) == {main.AGENT_BRAIN_MODEL}
          and main.AGENT_BRAIN_MODEL == "claude-opus-5-5")
    _h = _st2["conversations"]["50433340477"]
    check("agente: la cotización queda anotada en la memoria de la conversación",
          "[Cotización #EST-TEST creada para Ferretería Lempira" in _h[-1]["content"])
    check("agente: historial saneado (empieza en 'user', sin mensajes vacíos)",
          main._agent_history_msgs([{"role": "assistant", "content": "a"},
                                    {"role": "user", "content": ""},
                                    {"role": "user", "content": "b"}], "c")
          == [{"role": "user", "content": "b"}, {"role": "user", "content": "c"}])
finally:
    main.claude.messages.create = _orig_create
    for _k, _v in _orig.items():
        setattr(main, _k, _v)
    main._TEST_STATE.capture = None
    main._MODEL_COOLDOWN.clear()

# -- ruteo: en los números de Daniel la cotización va al agente
_orig_r = {k: getattr(main, k) for k in ("internal_agent_respond", "quote_agent",
                                         "load_state", "save_state", "forward_to_console",
                                         "confirmation_agent", "fetch_zoho_catalog")}
_routed = []
_state_r = {"orders": [], "conversations": {}, "conv_meta": {}}
main.internal_agent_respond = lambda f, n, t, st: _routed.append(("agent", t))
main.quote_agent = lambda f, n, t, st: _routed.append(("quote_agent", t))
main.confirmation_agent = lambda f, n, t, st, **k: _routed.append(("confirm", t))
main.load_state = lambda: _state_r
main.save_state = lambda st: None
main.forward_to_console = lambda *a, **k: None
main.fetch_zoho_catalog = lambda: []
main._TEST_STATE.capture = []
try:
    def _send(num, body):
        main.orchestrate({"from": num, "from_name": "DP", "type": "text",
                          "text": {"body": body}})
    _send("50433340477", "cotizar 10 libras de 800 de un octavo")
    check("ruteo: 'cotizar 10 libras de 800 de 1/8' (número de Daniel) → agente",
          _routed and _routed[-1][0] == "agent")
    _send("50433340477", "son 10 libras, no 1")
    check("ruteo: la corrección suelta también va al agente (con el contexto)",
          _routed[-1] == ("agent", "son 10 libras, no 1"))
    from datetime import datetime as _dt2, timedelta as _td2
    _state_r["conv_meta"]["50433340477"]["pending_confirmation"] = {
        "estimate_id": "E", "estimate_number": "EST-1", "customer_id": "C",
        "line_items": [], "total": 0,
        "expires_at": (_dt2.now() + _td2(minutes=20)).isoformat(),
        "awaiting_field_for_item": None}
    _send("50433340477", "el 1 eran 20 libras")
    check("ruteo: con cotización recién enviada, la corrección va al flujo de confirmación",
          _routed[-1][0] == "confirm")
    _send("50433340477", "cotización de 5 libras de 6011 a nombre de Pedro")
    check("ruteo: 'cotización de…' abre una nueva con el agente",
          _routed[-1][0] == "agent"
          and "pending_confirmation" not in _state_r["conv_meta"]["50433340477"])
    _state_r["conv_meta"]["50433340477"]["pending_quote"] = {
        "items": [{"name": "x"}],
        "asked_at": (_dt2.now() - _td2(hours=3)).isoformat()}
    _send("50433340477", "precio del 7018 de 1/8")
    check("ruteo: un pedido viejo a medias (3 h) ya no secuestra el mensaje",
          _routed[-1][0] == "agent"
          and "pending_quote" not in _state_r["conv_meta"]["50433340477"])
finally:
    for _k, _v in _orig_r.items():
        setattr(main, _k, _v)
    main._TEST_STATE.capture = None


# ─── 19. Vendedor asignado según el número (v32.1) ──────────────────────────
section("19. Vendedor de la cotización por número (v32.1)")

check("vendedor: los dos números de Daniel → ING. DANIEL PRADO",
      main._salesperson_for("50497041381") == main._salesperson_for("+504 3334-0477")
      == ("5751229000000603024", "ING. DANIEL PRADO"))
check("vendedor: 3174-2019 → EVA PINZON",
      main._salesperson_for("50431742019") == ("5751229000001734698", "EVA PINZON"))
check("vendedor: tablets y clientes → sin vendedor asignado",
      main._salesperson_for("50431742116") is None
      and main._salesperson_for("50499990000") is None)

_o19 = {k: getattr(main, k) for k in ("get_zoho_access_token", "zoho_get_or_create_customer",
                                      "_template_id_for_customer")}
_o19_post, _o19_put = main.httpx.post, main.httpx.put
_sent = []
class _Resp:
    def __init__(self, code, body): self.status_code, self._b, self.text = code, body, json.dumps(body)
    def json(self): return self._b
def _post_ok(url, **kw):
    _sent.append(kw["json"])
    return _Resp(201, {"estimate": {"estimate_number": "EST-X", "estimate_id": "1",
                                    "salesperson_id": kw["json"].get("salesperson_id", ""),
                                    "salesperson_name": "x"}})
main.get_zoho_access_token = lambda: "tok"
main.zoho_get_or_create_customer = lambda name, phone: "CUST1"
main._template_id_for_customer = lambda cid: ""
main.httpx.post = _post_ok
_li = [{"item_id": "i1", "name": "ELECTRODO 6011 DE 1/8 A.A.", "quantity": 10,
        "rate": 45.0, "unit": "LB"}]
try:
    main.zoho_create_estimate("Cliente", "50433340477", _li)
    check("vendedor: la estimación de Daniel lleva su salesperson_id (y NO el nombre)",
          _sent[-1].get("salesperson_id") == "5751229000000603024"
          and "salesperson_name" not in _sent[-1])
    main.zoho_create_estimate("Cliente", "50431742019", _li)
    check("vendedor: la estimación de Eva lleva el salesperson_id de EVA PINZON",
          _sent[-1].get("salesperson_id") == "5751229000001734698")
    main.zoho_create_estimate("Cliente", "50431742116", _li)
    check("vendedor: tablet de mostrador → no se manda vendedor",
          "salesperson_id" not in _sent[-1])

    _sent.clear()
    def _post_reject(url, **kw):
        _sent.append(dict(kw["json"]))
        if "salesperson_id" in kw["json"]:
            return _Resp(400, {"message": "Invalid value passed for salesperson_id"})
        return _Resp(201, {"estimate": {"estimate_number": "EST-Y", "estimate_id": "2"}})
    main.httpx.post = _post_reject
    _e = main.zoho_create_estimate("Cliente", "50497041381", _li)
    check("vendedor: si Zoho rechaza el id, la cotización igual se crea (sin vendedor)",
          _e and _e.get("estimate_number") == "EST-Y" and len(_sent) == 2
          and "salesperson_id" not in _sent[1])

    # Zoho acepta la estimación pero IGNORA el id → se corrige por nombre exacto
    _fix = []
    main.httpx.post = lambda url, **kw: _Resp(201, {"estimate": {
        "estimate_number": "EST-Z", "estimate_id": "3", "salesperson_id": ""}})
    main.httpx.put = lambda url, **kw: (_fix.append(kw["json"]), _Resp(200, {"estimate": {
        "estimate_number": "EST-Z", "estimate_id": "3",
        "salesperson_id": "5751229000000603024",
        "salesperson_name": "ING. DANIEL PRADO"}}))[1]
    _e3 = main.zoho_create_estimate("Cliente", "50433340477", _li)
    check("vendedor: si Zoho ignora el id, se asigna por el nombre exacto existente",
          len(_fix) == 1 and _fix[0].get("salesperson_name") == "ING. DANIEL PRADO"
          and _e3.get("salesperson_name") == "ING. DANIEL PRADO")

    _puts = []
    main.httpx.put = lambda url, **kw: (_puts.append(kw["json"]),
                                        _Resp(200, {"estimate": {"estimate_number": "EST-X"}}))[1]
    main.zoho_update_estimate("1", "CUST1", _li, salesperson_id="5751229000001734698")
    main.zoho_update_estimate("1", "CUST1", _li)
    check("vendedor: la corrección conserva el vendedor; sin dato no lo toca",
          _puts[0].get("salesperson_id") == "5751229000001734698"
          and "salesperson_id" not in _puts[1])
finally:
    for _k, _v in _o19.items():
        setattr(main, _k, _v)
    main.httpx.post, main.httpx.put = _o19_post, _o19_put


# ─── 20. Inoxidables: 308 ≠ 308L en electrodos (v32.2) ──────────────────────
section("20. Electrodo 308 sin L (v32.2)")

_CI = [
    {"item_id": "308_18", "item_name": "ELECTRODO 308-16 DE 1/8", "rate": 120, "stock_on_hand": 5301},
    {"item_id": "308_18n", "item_name": "ELECTRODO INOX. 308-16 DE 1/8 N", "rate": 160, "stock_on_hand": 5},
    {"item_id": "308_332", "item_name": "ELECTRODO 308-16 DE 3/32", "rate": 140, "stock_on_hand": 2878},
    {"item_id": "308_564w", "item_name": "ELECTRODO 308-16 5/64 W.A.", "rate": 350, "stock_on_hand": 0},
    {"item_id": "308L_18", "item_name": "ELECTRODO 308L-16 DE 1/8", "rate": 210, "stock_on_hand": 179},
    {"item_id": "308L_116", "item_name": "ELECTRODO 308L-16 DE 1/16", "rate": 395, "stock_on_hand": 158},
    {"item_id": "308L_332", "item_name": "ELECTRODO 308L-16 DE 3/32 A.A.", "rate": 210, "stock_on_hand": 88},
    {"item_id": "316L_332", "item_name": "ELECTRODO ACERO/INOX. 316L-16 DE 3/32", "rate": 330, "stock_on_hand": 351},
    {"item_id": "316_18", "item_name": "ELECTRODO 316-16 DE 1/8", "rate": 310, "stock_on_hand": 1953},
    {"item_id": "316L_18", "item_name": "ELECTRODO 316L-16 DE 1/8", "rate": 310, "stock_on_hand": 55},
    {"item_id": "v308L", "item_name": 'VARILLA DE APORTE ER308L 1/8" X 39"', "rate": 285, "stock_on_hand": 371},
]
_by = {i["item_id"]: i for i in _CI}
_g = lambda q, k: main._enforce_inox_grade(q, _by[k], _CI)["item_id"]
check("inox: 'electrodo 308 de 1/8' y el matcher dio 308L → 308-16 (el de más stock)",
      _g("electrodo 308 de 1/8", "308L_18") == "308_18")
check("inox: '308 de 3/32, 10 libras' ('libras' no cuenta como L) → 308-16",
      _g("10 libras de 308 de 3/32", "308L_332") == "308_332")
check("inox: pidió '308L de 1/8' y el matcher dio 308 → 308L-16",
      _g("electrodo 308L de 1/8", "308_18") == "308L_18"
      and _g("electrodo 308 L-16 1/8", "308_18") == "308L_18")
check("inox: '316 de 1/8' con match 316L → 316-16",
      _g("electrodo 316 1/8", "316L_18") == "316_18")
check("inox: '308 de 1/16' solo existe en L → no se cambia (el agente avisa)",
      _g("electrodo 308 de 1/16", "308L_116") == "308L_116")
check("inox: '316 de 3/32' solo existe en L → no se cambia",
      _g("316 de 3/32", "316L_332") == "316L_332")
check("inox: varilla de aporte 308 → se queda en ER308L",
      _g("varilla de aporte 308 de 1/8", "v308L") == "v308L")
check("inox: ya coincidía → intacto",
      _g("electrodo 308 de 1/8", "308_18") == "308_18"
      and _g("308L 3/32", "308L_332") == "308L_332")
check("inox: la regla está en el prompt del agente y en el de clientes",
      "SIN L" in main._AGENT_SYSTEM and "(SIN L)" in main.SUMIN_SYSTEM)


# ─── 21. Memoria: cachés livianos y con tope (v32.3) ────────────────────────
section("21. Cachés de documentos livianos y acotados (v32.3)")

_raw_bill = {**{f"campo_{i}": "x" * 40 for i in range(120)},
             "date": "2026-05-12", "vendor_name": "HANKOOK", "vendor_id": "V1",
             "currency_code": "USD", "exchange_rate": 26.5, "sub_total": 1000.0,
             "bill_number": "HWT250512SU-1",
             "landed_costs": [{"amount": 85.0, "name": "aduana"}],
             "billing_address": {"a": "b" * 200},
             "line_items": [{**{f"li_{i}": "y" * 30 for i in range(50)},
                             "item_id": "I1", "name": "MICROALAMBRE", "unit": "LB",
                             "quantity": 100.0, "rate": 14.34, "item_total": 1434.0}]}
_slim = main._slim_zoho_doc(_raw_bill, "bill_test")
check("caché: el documento liviano conserva lo que usa el costo liquidado",
      _slim["exchange_rate"] == 26.5 and _slim["sub_total"] == 1000.0
      and _slim["landed_costs"] == [{"amount": 85.0, "name": "aduana"}]
      and _slim["line_items"] == [{"item_id": "I1", "name": "MICROALAMBRE", "unit": "LB",
                                   "quantity": 100.0, "rate": 14.34, "item_total": 1434.0}])
check("caché: el liquidado da lo mismo con el documento liviano que con el completo",
      main._bill_landed_unit(_slim, _slim["line_items"][0])
      == main._bill_landed_unit(_raw_bill, _raw_bill["line_items"][0]))
check("caché: el documento liviano pesa menos del 5% del original",
      len(json.dumps(_slim)) < 0.05 * len(json.dumps(_raw_bill)))
_store = {}
for _i in range(50):
    main._cache_put(_store, _i, {"n": _i}, 10)
check("caché: tope respetado, salen los más viejos",
      len(_store) == 10 and list(_store)[0] == 40 and list(_store)[-1] == 49)
check("caché: documento vacío o inválido → {}",
      main._slim_zoho_doc({}) == {} and main._slim_zoho_doc(None) == {})
check("memoria: _rss_mb devuelve un número razonable", 10 < main._rss_mb() < 4000)


# ════════════════════════════════════════════════════════════════════════════
section("22. Cotizaciones que se cruzan, fila por número y memoria (v32.4)")
# ════════════════════════════════════════════════════════════════════════════
import tempfile as _tf
import threading as _th
import time as _time

# -- a) guardar el estado sin pisar lo que otro hilo escribió
_tmpdir = _tf.mkdtemp()
_orig_sf = main.STATE_FILE
main.STATE_FILE = os.path.join(_tmpdir, "state.json")
try:
    with open(main.STATE_FILE, "w") as _f:
        json.dump({"orders": [], "conversations": {"A": [], "B": []}, "conv_meta": {}}, _f)
    _ev1, _ev2 = _th.Event(), _th.Event()
    def _worker_a():
        st = main.load_state()
        _ev1.set(); _ev2.wait(5)                 # B guarda primero
        st["conversations"]["A"].append({"role": "user", "content": "de A"})
        main.get_conv_meta(st, "A")["x"] = 1
        main.save_state(st)
    def _worker_b():
        _ev1.wait(5)
        st = main.load_state()
        st["conversations"]["B"].append({"role": "user", "content": "de B"})
        main.save_state(st)
        _ev2.set()
    _ta, _tb = _th.Thread(target=_worker_a), _th.Thread(target=_worker_b)
    _ta.start(); _tb.start(); _ta.join(10); _tb.join(10)
    _final = json.load(open(main.STATE_FILE))
    check("estado: dos hilos guardan números distintos y no se pisan",
          [m["content"] for m in _final["conversations"]["A"]] == ["de A"]
          and [m["content"] for m in _final["conversations"]["B"]] == ["de B"]
          and _final["conv_meta"].get("A", {}).get("x") == 1, str(_final)[:200])
    _st = main.load_state()
    _st["conversations"].pop("B")
    main.save_state(_st)
    check("estado: borrar una conversación también se guarda",
          "B" not in json.load(open(main.STATE_FILE))["conversations"])
    check("estado: un dict que no vino de load_state se guarda entero",
          (main.save_state({"orders": [1], "conversations": {}, "conv_meta": {}}) or True)
          and json.load(open(main.STATE_FILE))["orders"] == [1])
finally:
    main.STATE_FILE = _orig_sf

# -- b) un mensaje a la vez por número; números distintos en paralelo
_orig_o = {k: getattr(main, k) for k in ("_orchestrate_one", "is_trusted_number",
                                         "_release_memory")}
_spans = []
def _slow_one(msg):
    t0 = _time.time(); _time.sleep(0.25)
    _spans.append((msg["from"], msg["text"]["body"], t0, _time.time()))
main._orchestrate_one = _slow_one
main.is_trusted_number = lambda p: True
main._release_memory = lambda: None
try:
    _msgs = [{"from": "50499990001", "type": "text", "text": {"body": "uno"}},
             {"from": "50499990001", "type": "text", "text": {"body": "dos"}},
             {"from": "50499990002", "type": "text", "text": {"body": "otro"}}]
    _ths = [_th.Thread(target=main.orchestrate, args=(m,)) for m in _msgs]
    for _t in _ths:
        _t.start(); _time.sleep(0.03)
    for _t in _ths:
        _t.join(10)
    _same = sorted([x for x in _spans if x[0] == "50499990001"], key=lambda x: x[2])
    _other = [x for x in _spans if x[0] == "50499990002"][0]
    check("fila: dos mensajes del MISMO número no se procesan a la vez",
          len(_same) == 2 and _same[1][2] >= _same[0][3] - 0.01, str(_same))
    check("fila: se respeta el orden de llegada",
          [x[1] for x in _same] == ["uno", "dos"])
    check("fila: otro número NO espera (corre en paralelo)",
          _other[2] < _same[0][3])
    check("fila: no quedan pendientes ni candados colgados",
          not main._PHONE_PENDING and not main._phone_lock("50499990001").locked())
finally:
    for _k, _v in _orig_o.items():
        setattr(main, _k, _v)

# -- c) mensajes seguidos de Daniel → un solo turno; clientes no se tocan
_b = [{"from": main.DANIEL_PHONE_2, "from_name": "Sumin", "type": "text",
       "text": {"body": "cotizame 2 boquillas P80 de 1.3"}},
      {"from": main.DANIEL_PHONE_2, "from_name": "Sumin", "type": "text",
       "text": {"body": "a nombre de sirel"}}]
_m = main._coalesce_messages(main.DANIEL_PHONE_2, [dict(x) for x in _b])
check("juntar: dos textos seguidos de Daniel → un mensaje con ambos, en orden",
      len(_m) == 1 and _m[0]["text"]["body"]
      == "cotizame 2 boquillas P80 de 1.3\na nombre de sirel")
_m = main._coalesce_messages("50488887777", [dict(x, **{"from": "50488887777"}) for x in _b])
check("juntar: los mensajes de clientes NO se juntan", len(_m) == 2)
_mix = [dict(_b[0]), {"from": main.DANIEL_PHONE_2, "type": "interactive",
                      "interactive": {"type": "list_reply"}}, dict(_b[1])]
_m = main._coalesce_messages(main.DANIEL_PHONE_2, _mix)
check("juntar: un toque de menú en medio no se mezcla con los textos",
      [x["type"] for x in _m] == ["text", "interactive", "text"])

# -- d) llegó otro mensaje mientras pensaba → se reprocesa todo junto
_orig_d = {k: getattr(main, k) for k in ("_agent_run", "wa_send", "load_state", "save_state",
                                         "forward_to_console", "is_conversation_paused",
                                         "_release_memory", "_brain_chain")}
_state_d = {"orders": [], "conversations": {}, "conv_meta": {}}
_sent_d, _runs_d = [], []
def _fake_run(model, system, tools, msgs, ctx):
    _runs_d.append(msgs[-1]["content"])
    if len(_runs_d) == 1:      # mientras "piensa" llega el segundo mensaje
        with main._PHONE_MUTEX:
            main._PHONE_PENDING.setdefault(main.DANIEL_PHONE_2, []).append(
                {"from": main.DANIEL_PHONE_2, "from_name": "Sumin", "type": "text",
                 "text": {"body": "a nombre de sirel"}})
        return "¿A nombre de quién?"
    return "Listo."
main._agent_run = _fake_run
main._brain_chain = lambda models: ["modelo-x"]
main.wa_send = lambda to, body: _sent_d.append(body)
main.load_state = lambda: _state_d
main.save_state = lambda st: None
main.forward_to_console = lambda *a, **k: None
main.is_conversation_paused = lambda p: False
main._release_memory = lambda: None
main._TEST_STATE.capture = []
try:
    main.orchestrate({"from": main.DANIEL_PHONE_2, "from_name": "Sumin", "type": "text",
                      "text": {"body": "mandame precio de la boquilla P80 de 1.3"}})
    check("reproceso: la pregunta intermedia NO se manda; sale una sola respuesta",
          _sent_d == ["Listo."], str(_sent_d))
    check("reproceso: el segundo turno ve los dos mensajes juntos",
          len(_runs_d) == 2 and _runs_d[1]
          == "mandame precio de la boquilla P80 de 1.3\na nombre de sirel", str(_runs_d))
    _h = _state_d["conversations"].get(main.DANIEL_PHONE_2, [])
    check("reproceso: queda UN solo intercambio en el historial",
          len(_h) == 2 and "sirel" in _h[0]["content"])
finally:
    for _k, _v in _orig_d.items():
        setattr(main, _k, _v)
    main._TEST_STATE.capture = None
    main._PHONE_PENDING.clear(); main._PHONE_REQUEUES.clear()

# -- e) contexto por episodios
_hist = [{"role": r, "content": f"m{i}"} for i, r in
         enumerate(["user", "assistant"] * 7)]
_now = _dt.now()
_meta = {"agent_ctx_n": 6, "agent_last_at": _now.isoformat(), "agent_last_stored": "m13"}
check("contexto: episodio en curso → solo sus mensajes",
      main._agent_ctx_window(_meta, _hist, "y el 7018?")[0] == 6)
_meta_q = dict(_meta, agent_ctx_n=2)
check("contexto: después de crear una cotización queda solo el último intercambio",
      main._agent_ctx_window(_meta_q, _hist, "consumidor final")[0] == 2
      and [m["content"] for m in main._agent_history_msgs(_hist, "consumidor final", 2)]
      == ["m12", "m13", "consumidor final"])
_meta_idle = dict(_meta, agent_last_at=(_now - _td(minutes=50)).isoformat())
check("contexto: 50 min sin hablar → solo el último intercambio",
      main._agent_ctx_window(_meta_idle, _hist, "Juan Pérez")[0] == 2)
_meta_old = dict(_meta, agent_last_at=(_now - _td(hours=6)).isoformat())
check("contexto: 6 horas después → empieza en limpio",
      main._agent_ctx_window(_meta_old, _hist, "cotizame 10 libras de 6011")[0] == 0
      and main._agent_history_msgs(_hist, "hola", 0) == [{"role": "user", "content": "hola"}])
check("contexto: 'olvida todo lo demás' → en limpio",
      main._agent_ctx_window(_meta, _hist, "Ok, olvida todo lo demás, sólo una cotización.")[0] == 0)
check("contexto: 'una cotización para otro cliente' → en limpio",
      main._agent_ctx_window(_meta, _hist, "Ok, ahora una cotización para otro cliente, "
                                           "me vas a cotizar dos rollos")[0] == 0)
check("contexto: 'lo del otro cliente… eso ya olvídalo' NO borra el pedido en curso",
      main._agent_ctx_window(_meta, _hist, "Si, pesa menos de 5 libras, lo del otro cliente "
                                           "de flujómetro eso ya olvídalo")[0] == 6)
_hist2 = _hist + [{"role": "user", "content": "costo del 6011"},
                  {"role": "assistant", "content": "🔒 costo…"}]
check("contexto: un 'cotizame…' completo y sin referencias a lo anterior → en limpio",
      main._agent_ctx_window(_meta, _hist, "Cotizame dos boquillas de 1.3 para P80 y dos de 1.5 "
                                           "y cuatro electrodos con envío a Tocoa")[0] == 0)
check("contexto: 'cotización de 700 libras de esta varilla' SÍ conserva lo anterior",
      main._agent_ctx_window(_meta, _hist, "Mandame cotización de 700 libras de esta varilla "
                                           "a nombre de Maldives")[0] == 6
      and main._agent_ctx_window(_meta, _hist, "cotización de 100 libras porfa")[0] == 6
      and main._agent_ctx_window(_meta, _hist, "Mandarme cotización de estos dos, porfa, y a "
                                               "nombre de Eduardo Madrid.")[0] == 6)
check("contexto: 'cotizala a nombre de…' o solo el cliente (sin productos) conserva lo anterior",
      main._agent_ctx_window(_meta, _hist, "cotizala a nombre de Roy David Gutiérrez Barahona "
                                           "por favor, 2 de cada una")[0] == 6
      and main._agent_ctx_window(_meta, _hist, "Hacé la cotización a nombre de Inversiones y "
                                               "Servicios Múltiples Castellanos RTN 05101987004259")[0] == 6)
check("contexto: lo que otro flujo agregó después (costos) también cuenta",
      main._agent_ctx_window(_meta, _hist2, "y el otro?")[0] == 8)
check("contexto: chat sin marca previa → hasta 14 mensajes (como antes)",
      main._agent_ctx_window({}, _hist, "hola")[0] == 14)
check("contexto: la regla de pedidos independientes está en el prompt del agente",
      "Cada pedido de cotización es INDEPENDIENTE" in main._AGENT_SYSTEM
      and "cambiar_cliente_cotizacion" in main._AGENT_SYSTEM)

# -- f) cambiar el cliente de la última cotización sin duplicarla
_orig_c = {k: getattr(main, k) for k in ("zoho_update_estimate", "zoho_get_or_create_customer",
                                         "zoho_get_estimate_pdf", "wa_send", "save_state",
                                         "_authorize_pricebook")}
_upd_calls, _sent_c = [], []
main.zoho_update_estimate = lambda eid, cid, lines, salesperson_id="": (
    _upd_calls.append((eid, cid, len(lines), salesperson_id)) or {"total": 379.5})
main.zoho_get_or_create_customer = lambda name, phone: "CF-1"
main.zoho_get_estimate_pdf = lambda eid: None
main.wa_send = lambda to, body: _sent_c.append(body)
main.save_state = lambda st: None
main._authorize_pricebook = lambda phone, name: (name, False, "")
try:
    _st_c = {"orders": [], "conversations": {}, "conv_meta": {}}
    _meta_c = main.get_conv_meta(_st_c, main.DANIEL_PHONE_2)
    _ctx_c = {"from_number": main.DANIEL_PHONE_2, "state": _st_c, "notes": []}
    _r = main._dispatch_agent_tool("cambiar_cliente_cotizacion", {"cliente": "Consumidor Final"},
                                   main.DANIEL_PHONE_2, _ctx_c)
    check("cambiar cliente: sin cotización reciente → error claro, nada se toca",
          "error" in _r and not _upd_calls)
    _meta_c["agent_last_quote"] = {
        "estimate_id": "E9", "estimate_number": "EST-007619", "customer_id": "SIREL",
        "customer_name": "Sirel", "total": 379.5, "at": _dt.now().isoformat(),
        "line_items": [{"item_id": "t1", "name": "P80 TIP 1.0 mm", "quantity": 1,
                        "rate": 85.0, "unit": "UND"}]}
    _r = main._dispatch_agent_tool("cambiar_cliente_cotizacion", {"cliente": "Consumidor Final"},
                                   main.DANIEL_PHONE_2, _ctx_c)
    check("cambiar cliente: actualiza LA MISMA cotización con el cliente nuevo y el vendedor",
          _r.get("ok") and _upd_calls == [("E9", "CF-1", 1, "5751229000000603024")],
          str(_upd_calls))
    check("cambiar cliente: queda anotado y la referencia actualizada",
          _ctx_c.get("quote_changed") and "EST-007619" in _ctx_c["notes"][0]
          and _meta_c["agent_last_quote"]["customer_name"] == "Consumidor Final"
          and any("EST-007619" in b for b in _sent_c))
    _r = main._dispatch_agent_tool("cambiar_cliente_cotizacion",
                                   {"cliente": "X", "estimate_number": "7125"},
                                   main.DANIEL_PHONE_2, _ctx_c)
    check("cambiar cliente: otro número de cotización → no toca la última",
          "error" in _r and len(_upd_calls) == 1)
    _r = main._dispatch_agent_tool("cambiar_cliente_cotizacion", {"cliente": "X"},
                                   "50488887777", {"from_number": "50488887777"})
    check("cambiar cliente: un número de cliente NO puede usarla", "error" in _r)
finally:
    for _k, _v in _orig_c.items():
        setattr(main, _k, _v)

# -- g) corrección de item conserva diámetro / peso
check("corrección: 'e71t-gs de 2 libras' sobre el de 0.035 de 10 lbs conserva 0.035",
      main._carry_item_specs("2 rollos de e71t-gs de 2 libras",
                             'MICROALAMBRE E71T-GS 0.035"(0.9mm) 10 LBS A.A.')
      == "2 rollos de e71t-gs de 2 libras 0.035")
check("corrección: 'er70s-6 de 0.045' sobre el de 33 lbs conserva el peso",
      main._carry_item_specs("er70s-6 de 0.045", "MICROALAMBRE ER70S-6 0.035 33 LBS A.A.")
      == "er70s-6 de 0.045 33 LBS")
check("corrección: electrodo por otro electrodo conserva el diámetro",
      main._carry_item_specs("7018", "ELECTRODO 6011 1/8 A.A.") == "7018 1/8")
check("corrección: si ya trae diámetro y peso no se toca",
      main._carry_item_specs("e71t-gs 0.030 de 2 libras",
                             'MICROALAMBRE E71T-GS 0.035"(0.9mm) 10 LBS A.A.')
      == "e71t-gs 0.030 de 2 libras")
check("corrección: producto de otro tipo → no arrastra nada",
      main._carry_item_specs("vidrio #12", "BOQUILLA PARA MIG SPOOLGUN 0.035 28mm")
      == "vidrio #12")

# -- h) flete y transcripción
_row, _c = main._expreco_match_destino("Danlí, El Paraíso", "SAN PEDRO SULA")
check("flete: 'Danlí, El Paraíso' → Danlí (ciudad, no el departamento)",
      bool(_row) and _row["destino"] == "DANLI", str((_row or {}).get("destino")) + str(_c))
_row, _c = main._expreco_match_destino("envío a El Paraíso", "SAN PEDRO SULA")
check("flete: 'El Paraíso' solo → El Paraíso", bool(_row) and _row["destino"] == "EL PARAISO")
_row, _c = main._expreco_match_destino("El Paraíso Copán", "SAN PEDRO SULA")
check("flete: 'El Paraíso, Copán' sigue siendo El Paraíso Copán",
      bool(_row) and _row["destino"] == "EL PARAISO COPAN", str((_row or {}).get("destino")))
check("transcripción: 'Daniel Paraíso' → Danlí, El Paraíso",
      "Danlí, El Paraíso" in main._clean_transcript("con envío hacia Daniel Paraíso a nombre de Antonio"))
check("transcripción: 'Spulgun 150' / 'Spoolcon 150' → Spoolgun",
      "Spoolgun 150" in main._clean_transcript("dos boquillas de Spulgun 150 de 0.9")
      and "Spoolgun 150" in main._clean_transcript("20 boquillas de la Spoolcon 150"))
check("transcripción: 'Antorcha Pio 80' → P80",
      main._clean_transcript("¿Qué vale la Antorcha Pio 80?") == "¿Qué vale la Antorcha P80?")
check("transcripción: 'Daniel' como nombre de cliente NO se toca",
      main._clean_transcript("a nombre de Daniel Pérez") == "a nombre de Daniel Pérez")

# -- i) costos con varias cosas → al agente
_orig_k = {k: getattr(main, k) for k in ("extract_items_for_quote", "fetch_zoho_catalog",
                                         "save_state", "wa_send", "match_product_to_catalog")}
main.extract_items_for_quote = lambda q, h: ([], "")
main.fetch_zoho_catalog = lambda: [{"item_id": "x", "item_name": "PORTA ELECTRODO 600 Amps"}]
main.save_state = lambda st: None
_sent_k = []
main.wa_send = lambda to, body: _sent_k.append(body)
try:
    _st_k = {"orders": [], "conversations": {}, "conv_meta": {}}
    _r = main.cost_agent(main.DANIEL_PHONE, "El costo de portaelectrodos 600 amps, el orange "
                         "y el costo de compra también del ancla sólida.", _st_k)
    check("costos: pregunta con varios productos que el extractor no separó → la toma el agente",
          _r is False and not _sent_k
          and "cost_mode_at" not in main.get_conv_meta(_st_k, main.DANIEL_PHONE))
finally:
    for _k, _v in _orig_k.items():
        setattr(main, _k, _v)

# -- j) memoria: cliente HTTP compartido y prompt de clientes
check("memoria: httpx.get/post salen por UN cliente compartido",
      isinstance(main._HTTP_CLIENT, main._httpx_real.Client)
      and main.httpx.Timeout is main._httpx_real.Timeout
      and main.httpx.HTTPError is main._httpx_real.HTTPError)
_seen = []
_orig_req = main._HTTP_CLIENT.get
main._HTTP_CLIENT.get = lambda url, **kw: _seen.append((url, kw)) or "resp"
try:
    check("memoria: main.httpx.get delega en el cliente compartido con sus argumentos",
          main.httpx.get("https://x.test/a", params={"q": 1}, timeout=7) == "resp"
          and _seen == [("https://x.test/a", {"params": {"q": 1}, "timeout": 7})])
finally:
    main._HTTP_CLIENT.get = _orig_req
check("memoria: _release_memory no revienta", main._release_memory() is None)
_sys_p = main._build_sumin_system("ocupo los consumibles de mi cortadora de plasma", [])
check("clientes: la regla de NO revelar el modelo de antorcha entra al hablar de plasma",
      "NO REVELAR EL MODELO DE ANTORCHA" in _sys_p and "foto del\n    difusor" in main.SUMIN_SYSTEM)


# ─── v32.5: caso Eva 15-dic — rollo ER70S-6 33 LBS salía como 600 HT ───────
_cat_rollos = [
    {"item_id": "a", "item_name": 'MICROALAMBRE ER70S-6 0.035" 11 LBS', "name": 'MICROALAMBRE ER70S-6 0.035" 11 LBS',
     "sku": "6010052", "unit": "ROLLO", "rate": 451.3},
    {"item_id": "b", "item_name": "MICROALAMBRE 600 HT DE 0.045 33 LBS A.A.", "name": "MICROALAMBRE 600 HT DE 0.045 33 LBS A.A.",
     "sku": "600HT", "unit": "ROLLO", "rate": 3500},
    {"item_id": "c", "item_name": 'MICROALAMBRE E71T-1C/1M 0.045"(1.2mm) 33 LBS', "name": 'MICROALAMBRE E71T-1C/1M 0.045"(1.2mm) 33 LBS',
     "sku": "E71T", "unit": "ROLLO", "rate": 1500},
    {"item_id": "d", "item_name": 'MICROALAMBRE COBRIZADO ER70S-6 0.035" ROLLO 33 LBS', "name": 'MICROALAMBRE COBRIZADO ER70S-6 0.035" ROLLO 33 LBS',
     "sku": "6010034", "unit": "LB", "rate": 27.88},
    {"item_id": "e", "item_name": 'MICROALAMBRE COBRIZ 0.045" ER70S-6 33 LBS.', "name": 'MICROALAMBRE COBRIZ 0.045" ER70S-6 33 LBS.',
     "sku": "6010029", "unit": "LB", "rate": 27.88},
]
_q_eva = '8 rollos Microalambre er70s-6 de 33 lbs de 0.035"'
_sw = main._enforce_weight_match(_q_eva, _cat_rollos[0], [_cat_rollos[1], _cat_rollos[2], _cat_rollos[0]])
check("rollo: el swap por peso NUNCA cambia de aleación (ER70S-6 ≠ 600 HT ni E71T-1)", _sw is None,
      f"devolvió {(_sw or {}).get('item_name')}")
_sw = main._enforce_weight_match(_q_eva, _cat_rollos[0], _cat_rollos[1:])
check("rollo: el swap elige el ER70S-6 0.035 de 33 LBS (mismo alambre y diámetro)",
      (_sw or {}).get("sku") == "6010034", f"devolvió {(_sw or {}).get('item_name')}")
_sw = main._enforce_weight_match("ROLLO MICROALAMBRE 70S 0.045 33 LBS A.A.", _cat_rollos[1], _cat_rollos)
check("rollo: corrección hablada '70S' sobre 600 HT → ER70S-6 0.045 33 LBS",
      (_sw or {}).get("sku") == "6010029", f"devolvió {(_sw or {}).get('item_name')}")
_orig_create = main.claude.messages.create
_prompts = []
def _fake_pick(**kw):
    _prompts.append(kw["messages"][0]["content"])
    r = MagicMock(); r.content = [MagicMock(text="6010034")]; return r
main.claude.messages.create = _fake_pick
try:
    _m = main.match_product_to_catalog(_q_eva, _cat_rollos, requested_unit="ROLLO")
finally:
    main.claude.messages.create = _orig_create
check("rollo: al pedir ROLLOS el matcher también ve los microalambres en LB con peso del rollo",
      (_m or {}).get("sku") == "6010034" and "6010034" in (_prompts[0] if _prompts else ""),
      f"devolvió {(_m or {}).get('item_name')}")
_cv = main._convert_units(8, "ROLLO", "LB", 27.88, product_name=_q_eva,
                          catalog_name='MICROALAMBRE COBRIZADO ER70S-6 0.035" ROLLO 33 LBS')
check("rollo: 8 ROLLOS de un item en LB de 33 LBS → 264 LB al precio por libra",
      _cv is not None and _cv[0] == 264 and _cv[1] == 27.88 and _cv[2] == "LB", str(_cv))
check("rollo: ROLLO→LB sin peso del rollo en el nombre → no convierte",
      main._convert_units(8, "ROLLO", "LB", 27.88, product_name="microalambre",
                          catalog_name="MICROALAMBRE ER70S-6") is None)


# ─── v32.5: línea de leads 3334-0477 (coexistencia) ────────────────────────
import tempfile as _tf
_orig_leads = (main.LEADS_PHONE_NUMBER_ID, main.LEADS_FILE, main.threading.Timer,
               main.orchestrate, main.wa_send)
_timers, _orch, _sent = [], [], []

class _FakeTimer:
    def __init__(self, secs, fn, args=None):
        self.secs, self.fn, self.args, self.cancelled = secs, fn, args or [], False
        _timers.append(self)
    def start(self): pass
    def cancel(self): self.cancelled = True
    def fire(self): self.fn(*self.args)

class _BG:
    def __init__(self): self.tasks = []
    def add_task(self, fn, *a): self.tasks.append((fn, a))

main.LEADS_PHONE_NUMBER_ID = "L2PNID"
main.LEADS_FILE = os.path.join(_tf.mkdtemp(), "leads.json")
main._LEADS.clear(); main._LEADS_QUEUE.clear(); main._LEADS_TIMERS.clear(); main._LEADS_SUM_TIMERS.clear()
main.threading.Timer = _FakeTimer
main.orchestrate = lambda m: _orch.append((m, getattr(main._LINE_TLS, "line", None)))
main.wa_send = lambda to, text: _sent.append((to, text))
try:
    _bg = _BG()
    _cust = "50488887777"
    main._route_webhook_change({"field": "messages", "value": {
        "metadata": {"phone_number_id": "L2PNID"},
        "contacts": [{"wa_id": _cust, "profile": {"name": "Taller López"}}],
        "messages": [{"from": _cust, "type": "text", "text": {"body": "precio de boquillas tweco 0.035"}}]}}, _bg)
    check("leads: mensaje que entra por el 3334-0477 va a leads_inbound (no directo al bot)",
          len(_bg.tasks) == 1 and _bg.tasks[0][0] is main.leads_inbound)
    _bg.tasks[0][0](*_bg.tasks[0][1])
    check("leads: el bot NO contesta de una — espera LEADS_WAIT_MIN (5 min) a Daniel",
          not _orch and len(_timers) == 1 and _timers[0].secs == 5 * 60)
    check("leads: las respuestas a ese cliente salen por la línea 3334-0477",
          main._wa_line_for(_cust)[0] == "L2PNID")
    check("leads: lo que va a Daniel o al equipo sale SIEMPRE por el 88402536",
          main._wa_line_for("50497041381")[0] == main.PHONE_NUMBER_ID
          and main._wa_line_for("50431742019")[0] == main.PHONE_NUMBER_ID)
    _timers[0].fire()
    check("leads: pasaron 5 min sin respuesta → el bot atiende por la línea 2 y avisa a Daniel",
          len(_orch) == 1 and _orch[0][1] == "leads"
          and any(to == "50497041381" and "Lead sin contestar" in t for to, t in _sent))
    # sigue escribiendo: el bot ya está atendiendo → respuesta inmediata
    main.leads_inbound({"from": _cust, "type": "text", "text": {"body": "son para una Tweco #4"}})
    check("leads: con el bot ya atendiendo, los mensajes siguientes se contestan sin esperar",
          len(_orch) == 2)
    # eco de un mensaje que mandó el BOT → no cuenta como Daniel
    main._leads_db()["sent_ids"].append("wamid.BOT1")
    main.leads_mark_human(_cust, {"id": "wamid.BOT1", "to": _cust})
    check("leads: el eco de un mensaje del propio bot NO lo saca del chat",
          main._leads_bot_engaged(main._leads_conv(_cust)))
    # Daniel escribe desde su app → el bot se retira
    _orig_ls, _orig_ss = main.load_state, main.save_state
    main.load_state = lambda: {"conversations": {}}
    main.save_state = lambda st: None
    try:
        main._route_webhook_change({"field": "smb_message_echoes", "value": {
            "metadata": {"phone_number_id": "L2PNID"},
            "message_echoes": [{"id": "wamid.DANIEL", "from": "50433340477", "to": _cust,
                                "type": "text", "text": {"body": "Hola, ya lo atiendo"}}]}}, _BG())
    finally:
        main.load_state, main.save_state = _orig_ls, _orig_ss
    main.leads_inbound({"from": _cust, "type": "text", "text": {"body": "ok gracias"}})
    check("leads: Daniel contestó desde su app → el bot se retira de ese chat",
          len(_orch) == 2 and not main._leads_bot_engaged(main._leads_conv(_cust)))
    # lead nuevo al que Daniel contesta dentro de los 5 min
    _c2 = "50477776666"
    _n_t = len(_timers)
    main.leads_inbound({"from": _c2, "type": "text", "text": {"body": "buenas, precio del 6011"}})
    main.leads_mark_human(_c2, {"id": "wamid.D2", "to": _c2})
    _timers[_n_t].fire()
    check("leads: si Daniel contesta antes de los 5 min, el bot nunca entra",
          len(_orch) == 2 and _timers[_n_t].cancelled)
    # familia/equipo escribiendo al 3334-0477 no es lead
    main.leads_inbound({"from": "50431742019", "type": "text", "text": {"body": "hola hijo"}})
    check("leads: un número autorizado que escribe al 3334-0477 no es lead (se ignora)",
          "50431742019" not in main._LEADS_QUEUE and len(_orch) == 2)
    # el mismo cliente escribe luego al 88402536 → vuelve a la línea del bot
    _bg3 = _BG()
    main._route_webhook_change({"field": "messages", "value": {
        "metadata": {"phone_number_id": "BOTPNID"},
        "messages": [{"from": _cust, "type": "text", "text": {"body": "hola"}}]}}, _bg3)
    check("leads: si el cliente escribe al 88402536, sus respuestas vuelven a salir por el bot",
          _bg3.tasks and _bg3.tasks[0][0] is main.orchestrate
          and main._wa_line_for(_cust)[0] == main.PHONE_NUMBER_ID)
    main._LINE_TLS.line = "leads"
    try:
        check("leads: en la línea 2 el prompt de clientes trae las reglas de consumibles MIG/plasma",
              "WHATSAPP PERSONAL DE DANIEL" in main._build_sumin_system("boquillas para plasma", []))
    finally:
        main._LINE_TLS.line = None
    check("leads: fuera de la línea 2 el prompt NO trae esa sección",
          "WHATSAPP PERSONAL DE DANIEL" not in main._build_sumin_system("boquillas para plasma", []))
finally:
    (main.LEADS_PHONE_NUMBER_ID, main.LEADS_FILE, main.threading.Timer,
     main.orchestrate, main.wa_send) = _orig_leads
    main._LEADS.clear()
check("leads: con WA_LEADS_PHONE_NUMBER_ID vacío todo sale por el 88402536",
      main._wa_line_for("50488887777")[0] == main.PHONE_NUMBER_ID)


# ─── Resumen final ─────────────────────────────────────────────────────────
print()
total = len(results)
failed = sum(1 for _, ok, _ in results if not ok)
passed = total - failed
print(f"\n{'=' * 70}")
print(f"RESUMEN: {passed}/{total} OK" + (f", {failed} fallaron" if failed else " 🎉"))
print(f"{'=' * 70}")

if failed:
    print("\nFallos:")
    for label, ok, detail in results:
        if not ok:
            print(f"  {FAIL} {label}" + (f"  ({detail})" if detail else ""))
    sys.exit(1)
sys.exit(0)
