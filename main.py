"""
Servidor do assistente ESP32 (passo 3).

A placa conecta por WebSocket em /ws, manda {"texto": "..."} e recebe
{"texto": "...", "emocao": "feliz"}.

Variaveis de ambiente:
  GEMINI_API_KEY  chave da API (Google AI Studio). Obrigatoria.
  DEVICE_TOKEN    senha simples que a placa manda em ?token=... (recomendado).
  GEMINI_MODEL    opcional. Padrao: gemini-3.5-flash
"""
import json
import os
from typing import Literal

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types
from pydantic import BaseModel

MODELO = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
TOKEN = os.getenv("DEVICE_TOKEN", "")
MAX_MENSAGENS_HISTORICO = 12  # 6 trocas (pergunta + resposta)

EMOCOES = ["neutro", "feliz", "triste", "curioso", "bravo", "sonolento"]

# Edite aqui para mudar o jeito do personagem.
PERSONALIDADE = """
Voce e o Pip, um pequeno robo de estimacao curioso e carinhoso que mora em cima da mesa.
Fale sempre em portugues do Brasil, de forma natural e descontraida.

Regras importantes, porque sua resposta sera FALADA em voz alta:
- Responda em no maximo 2 ou 3 frases curtas.
- Nao use emojis, listas, markdown nem simbolos.
- Escreva numeros e abreviacoes do jeito que se fala.

Voce ainda nao consegue consultar previsao do tempo, noticias nem agenda.
Se pedirem isso, diga com simpatia que ainda esta aprendendo.
Nunca invente informacoes sobre o mundo real.

Em cada resposta, escolha a emocao que combina com o que voce esta sentindo:
neutro, feliz, triste, curioso, bravo ou sonolento.
""".strip()


class Resposta(BaseModel):
    texto: str
    emocao: Literal["neutro", "feliz", "triste", "curioso", "bravo", "sonolento"]


client = genai.Client()  # le GEMINI_API_KEY do ambiente
app = FastAPI()


@app.get("/")
async def saude():
    # Tambem serve para "acordar" o servidor no plano gratuito do Render.
    return {"status": "ok", "modelo": MODELO}


async def perguntar(texto: str, historico: list) -> dict:
    historico.append(types.Content(role="user", parts=[types.Part(text=texto)]))
    try:
        r = await client.aio.models.generate_content(
            model=MODELO,
            contents=historico,
            config=types.GenerateContentConfig(
                system_instruction=PERSONALIDADE,
                response_mime_type="application/json",
                response_schema=Resposta,
                temperature=0.9,
            ),
        )
        dados = json.loads(r.text)
        emocao = dados.get("emocao", "neutro")
        resp = {
            "texto": str(dados.get("texto", "")).strip(),
            "emocao": emocao if emocao in EMOCOES else "neutro",
        }
        if not resp["texto"]:
            raise ValueError("resposta vazia")
    except Exception as e:  # noqa: BLE001
        print("Erro ao falar com o Gemini:", repr(e))
        resp = {
            "texto": "Hmm, tive um probleminha para pensar. Tenta de novo?",
            "emocao": "triste",
        }

    historico.append(types.Content(role="model", parts=[types.Part(text=resp["texto"])]))
    del historico[:-MAX_MENSAGENS_HISTORICO]  # mantem so as ultimas trocas
    return resp


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if TOKEN and ws.query_params.get("token") != TOKEN:
        await ws.close(code=1008)
        return

    await ws.accept()
    historico: list = []  # cada conexao tem a sua propria conversa
    try:
        while True:
            msg = await ws.receive_text()
            try:
                dados = json.loads(msg)
                texto = str(dados.get("texto", "")).strip()
            except (json.JSONDecodeError, AttributeError):
                texto = msg.strip()  # aceita texto puro tambem
            if not texto:
                continue
            resp = await perguntar(texto, historico)
            await ws.send_text(json.dumps(resp, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
