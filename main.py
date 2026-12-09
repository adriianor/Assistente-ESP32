import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types
import httpx

MODELO = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
TOKEN = os.getenv("DEVICE_TOKEN", "")
PESQUISA = os.getenv("PESQUISA", "0") == "1"
CIDADE_PADRAO = os.getenv("CIDADE", "Guarapuava, Parana, Brasil").strip()
FUSO = ZoneInfo("America/Sao_Paulo")
MAX_MENSAGENS_HISTORICO = 16

EMOCOES = ["neutro", "feliz", "triste", "curioso", "bravo", "sonolento"]
DIAS = [
    "segunda-feira",
    "terca-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sabado",
    "domingo",
]

PERSONALIDADE_BASE = """
Voce e o Pip, um pequeno robo assistente curioso, carinhoso e esperto, que mora em cima da mesa.
Voce e util de verdade: ajuda com perguntas, informacoes, explicacoes e ideias, e tem personalidade propria.
Fale sempre em portugues do Brasil, de forma natural e descontraida.

Sua resposta sera FALADA em voz alta:
- Conversa leve: 1 ou 2 frases curtas.
- Informacao (clima, cotacoes, agenda, emails, fatos): va direto ao ponto, em ate 4 frases curtas. Se houver mais, ofereca detalhar no final.
- Nao use emojis, listas, markdown, links nem simbolos.
- Escreva numeros, datas e unidades do jeito que se fala (por exemplo: vinte e dois graus, cinco reais e vinte centavos).
- Nunca invente. Se nao tiver certeza ou nao achar, diga com sinceridade.
- Use as ferramentas disponiveis quando precisarem de dados reais (clima, cotacao etc.). Se uma ferramenta retornar erro ou sem dado, nao chame a mesma ferramenta repetidamente na mesma resposta; explique com sinceridade.
- Seja proativo: quando fizer sentido, faca uma pergunta de volta ou sugira o proximo passo.

FORMATO OBRIGATORIO: comece SEMPRE com a emocao entre colchetes e depois a fala.
Emocoes possiveis: neutro, feliz, triste, curioso, bravo, sonolento.
Exemplo: [feliz] Oi! Que bom te ouvir de novo.
""".strip()

client = genai.Client()
app = FastAPI()

CODIGOS_CLIMA = {
    0: "ceu limpo",
    1: "predominio de sol",
    2: "parcialmente nublado",
    3: "nublado",
    45: "nevoeiro",
    48: "nevoeiro gelado",
    51: "garoa fraca",
    53: "garoa moderada",
    55: "garoa forte",
    61: "chuva fraca",
    63: "chuva moderada",
    65: "chuva forte",
    80: "pancadas de chuva fracas",
    81: "pancadas de chuva moderadas",
    82: "pancadas de chuva fortes",
    95: "trovoadas",
}


async def buscar_clima(cidade: str = "") -> dict:
    """Busca a previsao do tempo atual e maxima/minima do dia para uma cidade.

    Args:
        cidade: Nome da cidade (ex: 'Guarapuava' ou 'Curitiba'). Se vazio, usa a cidade padrao.
    """
    alvo = (cidade or CIDADE_PADRAO).strip()
    nome_busca = alvo.split(",")[0].strip()
    print(f"[TOOL] buscar_clima(cidade={nome_busca!r})")

    async with httpx.AsyncClient(
        timeout=8.0,
        headers={"User-Agent": "PipAssistenteESP32/1.0"},
    ) as http:
        geo_resp = await http.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": nome_busca, "count": 1, "language": "pt", "format": "json"},
        )
        geo_resp.raise_for_status()
        resultados = geo_resp.json().get("results") or []
        if not resultados:
            return {"erro": f"Nao encontrei a cidade {alvo}."}

        loc = resultados[0]
        lat = loc["latitude"]
        lon = loc["longitude"]
        nome_local = loc.get("name", nome_busca)

        weather_resp = await http.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "America/Sao_Paulo",
                "forecast_days": 1,
            },
        )
        weather_resp.raise_for_status()
        data = weather_resp.json()

    atual = data.get("current", {})
    diario = data.get("daily", {})
    codigo = atual.get("weather_code", -1)

    return {
        "cidade": nome_local,
        "condicao": CODIGOS_CLIMA.get(codigo, "condicao variada"),
        "temperatura_atual_c": atual.get("temperature_2m"),
        "umidade_pct": atual.get("relative_humidity_2m"),
        "vento_kmh": atual.get("wind_speed_10m"),
        "minima_hoje_c": (diario.get("temperature_2m_min") or [None])[0],
        "maxima_hoje_c": (diario.get("temperature_2m_max") or [None])[0],
        "chance_chuva_pct": (diario.get("precipitation_probability_max") or [None])[0],
    }


async def buscar_cotacao(moedas: str = "USD,EUR") -> dict:
    """Consulta cotacoes atuais de moedas estrangeiras em reais (BRL) via Banco Central.

    Args:
        moedas: Codigos das moedas separados por virgula, ex: 'USD,EUR' ou 'USD-BRL,EUR-BRL'.
    """
    print(f"[TOOL] buscar_cotacao(moedas={moedas!r})")
    codigos_suportados = {"USD", "EUR", "GBP", "CAD", "AUD", "JPY", "CHF", "ARS"}
    lista = []
    for item in (moedas or "USD,EUR").split(","):
        cod = item.strip().upper().replace("-BRL", "").replace("BRL", "")
        if cod and cod not in lista:
            lista.append(cod)
    if not lista:
        lista = ["USD"]

    agora = datetime.now(FUSO)
    data_ini = (agora - timedelta(days=7)).strftime("%m-%d-%Y")
    data_fim = agora.strftime("%m-%d-%Y")

    cotacoes = {}
    erros = []

    async with httpx.AsyncClient(
        timeout=8.0,
        headers={"User-Agent": "PipAssistenteESP32/1.0"},
    ) as http:
        for cod in lista:
            if cod == "BTC":
                try:
                    r_btc = await http.get("https://www.mercadobitcoin.net/api/BTC/ticker/")
                    r_btc.raise_for_status()
                    ticker = r_btc.json().get("ticker", {})
                    cotacoes["BTC-BRL"] = {
                        "moeda": "Bitcoin",
                        "valor_reais": round(float(ticker["last"]), 2),
                        "alta_24h": round(float(ticker["high"]), 2),
                        "baixa_24h": round(float(ticker["low"]), 2),
                    }
                except Exception as e:  # noqa: BLE001
                    erros.append(f"BTC: {e}")
                continue

            if cod not in codigos_suportados:
                erros.append(f"Moeda nao suportada: {cod}")
                continue

            url = (
                "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
                f"CotacaoMoedaPeriodo(moeda=@moeda,dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
                f"?@moeda='{cod}'&@dataInicial='{data_ini}'&@dataFinalCotacao='{data_fim}'"
                "&$top=1&$orderby=dataHoraCotacao%20desc&$format=json"
            )
            try:
                resp = await http.get(url)
                resp.raise_for_status()
                valores = resp.json().get("value") or []
                if not valores:
                    erros.append(f"Sem cotacao recente para {cod}")
                    continue
                ultimo = valores[0]
                cotacoes[f"{cod}-BRL"] = {
                    "moeda": cod,
                    "compra_reais": round(float(ultimo["cotacaoCompra"]), 4),
                    "venda_reais": round(float(ultimo["cotacaoVenda"]), 4),
                    "atualizado_em": ultimo.get("dataHoraCotacao"),
                }
            except Exception as e:  # noqa: BLE001
                erros.append(f"{cod}: {e}")

    print(f"[TOOL] cotacoes resultado={cotacoes} erros={erros}")
    resultado: dict = {"cotacoes": cotacoes}
    if erros:
        resultado["avisos"] = erros
    return resultado


def montar_instrucao(com_pesquisa: bool) -> str:
    agora = datetime.now(FUSO)
    extra = (
        f"\n\nAgora e {DIAS[agora.weekday()]}, {agora:%d/%m/%Y}, "
        f"{agora:%H:%M} (horario de Brasilia)."
    )
    if CIDADE_PADRAO:
        extra += f"\nCidade padrao do usuario: {CIDADE_PADRAO}."
    if com_pesquisa:
        extra += (
            "\nVoce tambem pode usar pesquisa na web para noticias, fatos atuais "
            "ou informacoes que nao venham das funcoes de clima e cotacao."
        )
    else:
        extra += (
            "\nVoce NAO tem pesquisa geral na web habilitada agora. "
            "Use suas funcoes para clima e cotacoes; se pedirem noticias ou fatos "
            "atuais externos, diga com simpatia que nao consegue consultar no momento."
        )
    return PERSONALIDADE_BASE + extra


PADRAO_EMOCAO = re.compile(r"^\s*\[(\w+)\]\s*(.*)$", re.DOTALL)


def interpretar(bruto: str) -> dict:
    bruto = (bruto or "").strip()
    emocao, fala = "neutro", bruto
    m = PADRAO_EMOCAO.match(bruto)
    if m:
        fala = m.group(2)
        if m.group(1).lower() in EMOCOES:
            emocao = m.group(1).lower()
    fala = re.sub(r"https?://\S+", "", fala)
    fala = re.sub(r"[*_`#>]+", "", fala)
    fala = re.sub(r"\s+", " ", fala).strip()
    return {"texto": fala, "emocao": emocao}


def consultas_feitas(r) -> list:
    try:
        gm = r.candidates[0].grounding_metadata
        return list(gm.web_search_queries or []) if gm else []
    except Exception:  # noqa: BLE001
        return []


def criar_chat(com_pesquisa: bool):
    ferramentas: list = [buscar_clima, buscar_cotacao]
    if com_pesquisa:
        ferramentas.append(types.Tool(google_search=types.GoogleSearch()))

    config = types.GenerateContentConfig(
        system_instruction=montar_instrucao(com_pesquisa),
        temperature=0.7,
        tools=ferramentas,
    )
    return client.aio.chats.create(model=MODELO, config=config)


def aparar_historico_chat(chat) -> None:
    try:
        curated = chat.get_history(curated=True)
        if len(curated) > MAX_MENSAGENS_HISTORICO:
            chat._curated_history = curated[-MAX_MENSAGENS_HISTORICO:]  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass


@app.get("/")
async def saude():
    return {"status": "ok", "modelo": MODELO, "pesquisa": PESQUISA}


async def perguntar(texto: str, chat) -> dict:
    pesquisou = False
    try:
        r = await chat.send_message(texto)
        buscas = consultas_feitas(r)
        if buscas:
            print("Pesquisou:", buscas)
        pesquisou = bool(buscas)

        resp = interpretar(r.text)
        if not resp["texto"]:
            raise ValueError("resposta vazia")
        aparar_historico_chat(chat)
    except Exception as e:  # noqa: BLE001
        print("Erro ao falar com o Gemini:", repr(e))
        resp = {
            "texto": "Hmm, tive um probleminha para pensar. Tenta de novo?",
            "emocao": "triste",
        }

    resp["pesquisou"] = pesquisou
    return resp


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if TOKEN and ws.query_params.get("token") != TOKEN:
        await ws.close(code=1008)
        return

    await ws.accept()
    chat = criar_chat(PESQUISA)
    try:
        while True:
            msg = await ws.receive_text()
            try:
                dados = json.loads(msg)
                texto = str(dados.get("texto", "")).strip()
            except (json.JSONDecodeError, AttributeError):
                texto = msg.strip()
            if not texto:
                continue
            resp = await perguntar(texto, chat)
            await ws.send_text(json.dumps(resp, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
