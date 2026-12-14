import hashlib
import hmac
import json
import logging
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from openai import AsyncOpenAI

from app.config import settings
from app.prompts import SYSTEM_PROMPT, MEDIA_PROMPT

from fastapi.staticfiles import StaticFiles


from app.message_repository import (
    save_message,
    mark_processing,
    save_response,
    finish_message,
    get_conversation_history,
)


# CONFIGURACION
app = FastAPI(title="WhatsApp Hotel Assistant")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ai = AsyncOpenAI(
    api_key=settings.openai_api_key,
    max_retries=0,
)

KNOWLEDGE_FILE = (
    Path(__file__).resolve().parent.parent / "knowledge.txt"
)


# EXTRAER NOMBRE DEL USUARIO
def extract_user_name(
    value: dict,
    phone: str,
) -> str | None:

    for contact in value.get("contacts", []):

        if contact.get("wa_id") != phone:
            continue

        full_name = contact.get("profile", {}).get("name")

        if not isinstance(full_name, str):
            return None

        parts = full_name.strip().split()

        if not parts:
            return None

        first_name = parts[0]

        # Validar que el nombre sea razonable
        if not first_name.isalpha() or len(first_name) > 40:
            return None

        return first_name.capitalize()

    return None


# CATÁLOGO DE ARCHIVOS OFICIALES (solo administrado por el hotel)
MEDIA_CATALOG_FILE = KNOWLEDGE_FILE.with_name("media_catalog.json")
RATES_FILE = KNOWLEDGE_FILE.with_name("rates_2027.txt")
MEDIA_ROOT = KNOWLEDGE_FILE.parent / "media"
MEDIA_TYPES = {"image", "video", "document"}

# ARCHIVOS MULTIMEDIA PUBLICOS
PUBLIC_MEDIA_ROOT = MEDIA_ROOT / "public"

app.mount(
    "/media",
    StaticFiles(directory=str(PUBLIC_MEDIA_ROOT)),
    name="media",
)


def local_media_path(asset: dict) -> Path | None:
    """Archivos locales autorizados: PDF dentro de media/, nunca rutas del usuario."""
    relative = asset.get("path")
    if asset.get("type") != "document" or not isinstance(relative, str):
        return None
    try:
        candidate = (KNOWLEDGE_FILE.parent / relative).resolve()
        if (not candidate.is_relative_to(MEDIA_ROOT.resolve())
                or candidate.suffix.lower() != ".pdf"
                or not candidate.is_file()):
            return None
        return candidate
    except (OSError, ValueError, RuntimeError):
        return None


def load_media_catalog(today: date | None = None) -> dict[str, list[dict]]:
    try:
        raw = json.loads(
            MEDIA_CATALOG_FILE.read_text(encoding="utf-8-sig")
        )
    except (OSError, ValueError):
        logger.exception("Error cargando catálogo multimedia")
        return {}
    if not isinstance(raw, dict):
        return {}
    
    logger.info(
    "CATALOG PATH: %s",
    MEDIA_CATALOG_FILE
    )

    logger.info(
        "RAW CATALOG: %s",
        {
            category: len(assets)
            for category, assets in raw.items()
            if isinstance(assets, list)
        }
    )

    today = today or datetime.now(timezone(timedelta(hours=-3))).date()
    catalog = {}
    for category, assets in raw.items():
        if not isinstance(assets, list):
            continue
        valid = []
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            kind, link = asset.get("type"), asset.get("link")
            if not isinstance(kind, str) or kind not in MEDIA_TYPES:
                continue
            try:
                if "path" in asset:
                    if local_media_path(asset) is None or "link" in asset:
                        continue
                else:
                    if not isinstance(link, str):
                        continue
                    url = urlsplit(link)
                    if url.scheme != "https" or not url.hostname or url.username or url.password:
                        continue
                # Fechas de distribución operativa, no garantía comercial de precios.
                if category == "tarifario":
                    if kind != "document" or not asset.get("valid_from") or not asset.get("valid_until"):
                        continue
                if "valid_from" in asset and today < date.fromisoformat(asset["valid_from"]):
                    continue
                if "valid_until" in asset and today > date.fromisoformat(asset["valid_until"]):
                    continue
            except (TypeError, ValueError):
                continue
            valid.append(asset)
        if valid:
            catalog[category] = valid

    logger.info(
    "VALIDATED CATALOG: %s",
    {
        category: len(assets)
        for category, assets in catalog.items()
    }
    )

    return catalog


# GENERAR RESPUESTA CON OPENAI
async def generate_answer(
    message: str,
    user_name: str | None = None,
    history: list[dict[str, str]] | None = None,
    catalog: dict[str, list[dict]] | None = None,
) -> tuple[str, str | None, str | None, str]:
    knowledge = KNOWLEDGE_FILE.read_text(encoding="utf-8")
    history = history or []
    catalog = catalog or {}
    today = datetime.now(timezone(timedelta(hours=-3))).date()
    if catalog.get("tarifario"):
        try:
            knowledge += "\n\n" + RATES_FILE.read_text(encoding="utf-8")
        except OSError:
            logger.warning("Tabla de tarifas no disponible; no cotizar importes")
    available = {
        category: sorted({asset["type"] for asset in assets})
        for category, assets in catalog.items()
    }
    
    logger.info("MEDIA CATALOG: %s", available)

    logger.info(
        "RATES FILE EXISTS: %s",
        RATES_FILE.is_file()
    )

    logger.info(
        "PDF EXISTS: %s",
        (MEDIA_ROOT / "tarifas_2027.pdf").is_file()
    )

    context = {
        "user_name": user_name,
        "is_first_message": not bool(history),
        "message": message,
    }
    response = await ai.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {"role": "system", "content": (
                SYSTEM_PROMPT + "\n\n" + MEDIA_PROMPT
                + "\n\nBASE DE CONOCIMIENTO:\n" + knowledge
                + "\n\nFECHA ACTUAL EN ARGENTINA: " + today.isoformat()
                + "\n\nARCHIVOS DISPONIBLES (categorías y tipos):\n"
                + json.dumps(available, ensure_ascii=False)
            )},
            *history,
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
        ],
        response_format={"type": "json_object"},
        reasoning_effort="low",
        max_completion_tokens=1500,
    )
    content = response.choices[0].message.content
    if not content:
        raise RuntimeError("OpenAI devolvio una respuesta vacia")
    result = json.loads(content)

    logger.info(
    "OPENAI MEDIA SELECTION: category=%s, type=%s",
    result.get("media_category"),
    result.get("media_type"),
    )

    if not isinstance(result, dict):
        raise RuntimeError("Respuesta JSON invalida")
    answer = result.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise RuntimeError("Respuesta de texto invalida")
    category, kind = result.get("media_category"), result.get("media_type")
    if (not isinstance(category, str) or not isinstance(kind, str)
            or kind not in available.get(category, [])):
        category = kind = None
    language = result.get("language")
    language = language.lower().split("-")[0] if isinstance(language, str) else "es"
    return answer.strip(), category, kind, language


# ENVIAR MENSAJE POR WHATSAPP
async def send_message(phone: str, message: str):

    # Normalizacion provisional para numeros argentinos
    # utilizada en las pruebas del MVP.
    if phone.startswith("549"):
        phone = "54" + phone[3:]

    logger.info("Enviando respuesta a WhatsApp")

    url = (
        f"https://graph.facebook.com/"
        f"{settings.meta_graph_api_version}/"
        f"{settings.whatsapp_phone_number_id}/messages"
    )

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone,
        "type": "text",
        "text": {
            "preview_url": True,
            "body": message,
        },
    }

    async with httpx.AsyncClient(timeout=15.0) as client:

        response = await client.post(
            url,
            headers={
                "Authorization": (
                    f"Bearer {settings.whatsapp_access_token}"
                )
            },
            json=payload,
        )

        if response.status_code >= 400:
            logger.error(
                "WhatsApp API error %s: %s",
                response.status_code,
                response.text,
            )

        response.raise_for_status()


# ENVIAR ARCHIVOS POR WHATSAPP
async def send_media(phone: str, asset: dict) -> None:
    # Se conserva la normalización provisional del MVP.
    if phone.startswith("549"):
        phone = "54" + phone[3:]
    kind = asset["type"]
    base_url = (
        f"https://graph.facebook.com/{settings.meta_graph_api_version}/"
        f"{settings.whatsapp_phone_number_id}"
    )
    headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        if "path" in asset:
            path = local_media_path(asset)
            if path is None:
                raise ValueError("Archivo local no disponible")
            with path.open("rb") as file:
                upload = await client.post(
                    f"{base_url}/media",
                    headers=headers,
                    data={"messaging_product": "whatsapp", "type": "application/pdf"},
                    files={"file": (path.name, file, "application/pdf")},
                )
            upload.raise_for_status()
            media_id = upload.json().get("id")
            if not isinstance(media_id, str) or not media_id:
                raise ValueError("Meta no devolvió un ID multimedia válido")
            media = {"id": media_id}
        else:
            media = {"link": asset["link"]}
        if kind == "document":
            media["filename"] = asset.get("filename") or "Tarifario.pdf"
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone,
            "type": kind,
            kind: media,
        }
        response = await client.post(
            f"{base_url}/messages", headers=headers, json=payload
        )
        response.raise_for_status()


def media_failure_message(language: str) -> str:
    # Mensaje de contingencia en los tres idiomas principales del hotel.
    return {
        "es": "No pude enviar todos los archivos en este momento. Podés consultarnos por ellos en el hotel.",
        "en": "I couldn't send all the files right now. Please contact the hotel for assistance.",
        "pt": "Não consegui enviar todos os arquivos agora. Entre em contato com o hotel para obter ajuda.",
    }.get(language, "I couldn't send all the files right now. Please contact the hotel.")


async def send_category_media(phone: str, assets: list[dict], kind: str) -> bool:
    matching = [asset for asset in assets if asset["type"] == kind]
    selected = matching[:3 if kind == "image" else 1]
    success = bool(selected)
    for asset in selected:
        try:
            await send_media(phone, asset)
        except (httpx.HTTPError, OSError, ValueError):
            logger.warning("No se pudo enviar un archivo de tipo %s", kind, exc_info=True)
            success = False
    return success


# VERIFICACION DEL WEBHOOK DE META
@app.get("/webhook", response_class=PlainTextResponse)
def verify_webhook(
    mode: str | None = Query(None, alias="hub.mode"),
    token: str | None = Query(None, alias="hub.verify_token"),
    challenge: str | None = Query(None, alias="hub.challenge"),
):

    if (
        mode == "subscribe"
        and token == settings.whatsapp_verify_token
        and challenge is not None
    ):
        return challenge

    raise HTTPException(
        status_code=403,
        detail="Invalid verification token",
    )


# RECEPCION DE MENSAJES DE WHATSAPP
@app.post("/webhook")
async def receive_message(request: Request):

    body = await request.body()

    # Verificar firma de Meta
    signature = request.headers.get(
        "X-Hub-Signature-256", ""
    )

    expected = "sha256=" + hmac.new(
        settings.meta_app_secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(signature, expected):
        raise HTTPException(
            status_code=403,
            detail="Invalid signature",
        )

    # Leer JSON
    try:
        data = await request.json()

    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid JSON",
        )

    # RECORRER EVENTOS
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):

            value = change.get("value", {})

            if (
                value.get("metadata", {}).get("phone_number_id")
                != settings.whatsapp_phone_number_id
            ):
                continue

            for message in value.get("messages", []):

                if message.get("type") != "text":
                    continue

                message_id = message.get("id")
                phone = message.get("from")
                text = message.get(
                    "text", {}
                ).get("body", "").strip()

                if not message_id or not phone or not text:
                    continue

                # Obtener nombre del usuario
                user_name = extract_user_name(value, phone)

                # Guardar mensaje y detectar duplicados
                try:
                    is_new = await save_message(
                        message_id,
                        phone,
                        text,
                    )

                except Exception:
                    logger.exception(
                        "Error guardando mensaje en PostgreSQL"
                    )

                    raise HTTPException(
                        status_code=503,
                        detail="Database unavailable",
                    )

                if not is_new:
                    logger.info(
                        "Mensaje duplicado: %s",
                        message_id,
                    )
                    continue

                try:
                    await mark_processing(message_id)

                    # Recuperar las últimas 6 interacciones exitosas
                    # de las últimas 24 horas. El mensaje actual está
                    # en processing, por lo que no aparece en el historial.
                    history = await get_conversation_history(phone, limit=6)

                    # Generar respuesta personalizada con memoria
                    catalog = load_media_catalog()
                    answer, category, kind, language = await generate_answer(
                        message=text,
                        user_name=user_name,
                        history=history,
                        catalog=catalog,
                    )

                    # Guardar respuesta antes de enviarla
                    await save_response(
                        message_id,
                        answer,
                    )

                    # Enviar respuesta por WhatsApp
                    await send_message(phone, answer)

                    if category and kind:
                        success = await send_category_media(phone, catalog[category], kind)
                        if not success:
                            fallback = media_failure_message(language)
                            try:
                                await send_message(phone, fallback)
                            except httpx.HTTPError:
                                logger.warning("No se pudo enviar aviso multimedia")
                            else:
                                # No marcar como fallido un texto que ya se envió.
                                try:
                                    await save_response(message_id, answer + "\n" + fallback)
                                except Exception:
                                    logger.exception("No se pudo guardar aviso multimedia")

                    await finish_message(
                        message_id,
                        "sent",
                    )

                    logger.info(
                        "Mensaje enviado: %s",
                        message_id,
                    )

                except Exception:
                    logger.exception(
                        "Error procesando mensaje: %s",
                        message_id,
                    )

                    try:
                        await finish_message(
                            message_id,
                            "failed",
                        )

                    except Exception:
                        logger.exception(
                            "No se pudo actualizar el estado: %s",
                            message_id,
                        )

    return {"status": "ok"}


# HEALTH CHECK
@app.get("/health")
def health():
    return {"status": "ok"}


# PRIVACY HTML
@app.get("/privacy", response_class=HTMLResponse)
async def privacy_policy():
    file_path = Path(__file__).with_name("privacy.html")
    return HTMLResponse(
        content=file_path.read_text(encoding="utf-8")
    )

