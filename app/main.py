import hashlib
import hmac
import json
import logging
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from openai import AsyncOpenAI

from app.config import settings
from app.prompts import SYSTEM_PROMPT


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


# GENERAR RESPUESTA CON OPENAI
async def generate_answer(
    message: str,
    user_name: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> str:

    knowledge = KNOWLEDGE_FILE.read_text(
        encoding="utf-8"
    )

    history = history or []

    user_context = {
        "user_name": user_name,
        "is_first_message": not bool(history),
        "message": message,
    }

    response = await ai.chat.completions.create(
        model=settings.openai_model,
        messages=[
            {
                "role": "system",
                "content": (
                    SYSTEM_PROMPT
                    + "\n\nBASE DE CONOCIMIENTO:\n"
                    + knowledge
                ),
            },
            *history,
            {
                "role": "user",
                "content": json.dumps(
                    user_context,
                    ensure_ascii=False,
                ),
            },
        ],
        max_tokens=250,
    )

    answer = response.choices[0].message.content

    if not answer or not answer.strip():
        raise RuntimeError(
            "OpenAI devolvio una respuesta vacia"
        )

    return answer.strip()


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
                    answer = await generate_answer(
                        message=text,
                        user_name=user_name,
                        history=history,
                    )

                    # Guardar respuesta antes de enviarla
                    await save_response(
                        message_id,
                        answer,
                    )

                    # Enviar respuesta por WhatsApp
                    await send_message(phone, answer)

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

