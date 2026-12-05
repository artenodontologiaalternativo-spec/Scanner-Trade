# -*- coding: utf-8 -*-
"""Sonda da brapi.dev: volatilidade implicita e IV Rank de opcoes da B3.

Por que existe: o scanner calcula volatilidade REALIZADA (vol40, desvio dos
fechamentos em 40 pregoes). Isso nao e implicita. Para decidir se vale vender
premio falta a implicita, que hoje o Andre le a mao no opcoes.net.br.

A brapi.dev tem os dois numeros por API. Opcoes estao no plano Pro (R$ 139,99
por mes), MAS a documentacao diz, textualmente: "Sem token, os endpoints
aceitam so `underlying=PETR4` ou `symbol` com prefixo `PETR`". Entao o caminho
inteiro da para testar de graca no PETR4 antes de pagar qualquer coisa.

Roda no Render porque o ambiente local do Claude nao alcanca brapi.dev (o
proxy recusa). O resultado sai no log, com prefixo BRAPI.

Endpoints usados (confirmados na doc em 05/12/2026):
  /api/v2/options/expirations?underlying=PETR4
  /api/v2/options/analytics?underlying=PETR4&expirationDate=AAAA-MM-DD
  /api/v2/options/iv-rank?underlying=PETR4

ATENCAO na leitura: a brapi devolve iv e ivRank em DECIMAL (0 a 1). O corte do
Andre e em escala 0 a 100 (abaixo de 20, acima de 80), entao aqui tudo e
multiplicado por 100 antes de sair.
"""
import json
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://brapi.dev/api/v2/options"
TEMPO_LIMITE = 25
CABECALHO = {"User-Agent": "scanner-trade/1.0 (+estudo pessoal)",
             "Accept": "application/json"}


def _buscar(caminho, **params):
    """GET em JSON. Devolve (dados, None) ou (None, descricao do erro)."""
    url = BASE + caminho + "?" + urllib.parse.urlencode(params)
    pedido = urllib.request.Request(url, headers=CABECALHO)
    try:
        with urllib.request.urlopen(pedido, timeout=TEMPO_LIMITE) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        try:
            corpo = e.read().decode("utf-8")[:300]
        except Exception:
            corpo = ""
        return None, f"HTTP {e.code} em {caminho} — {corpo}"
    except Exception as e:
        return None, f"{type(e).__name__} em {caminho} — {repr(e)[:200]}"


def _pct(v):
    """Decimal da brapi -> percentual, ou None."""
    return None if v is None else round(float(v) * 100, 2)


def vencimentos(ativo="PETR4"):
    d, erro = _buscar("/expirations", underlying=ativo)
    if erro:
        return None, erro
    return d.get("expirations") or [], None


def escolher_vencimento(lista, alvo=None, minimo_dias=20, hoje=None):
    """O vencimento alvo, se existir na lista; senao o primeiro com prazo."""
    if not lista:
        return None
    if alvo and alvo in lista:
        return alvo
    from datetime import date
    hoje = hoje or date.today()
    for v in sorted(lista):
        try:
            a, m, d = (int(x) for x in v.split("-"))
        except Exception:
            continue
        if (date(a, m, d) - hoje).days >= minimo_dias:
            return v
    return sorted(lista)[-1]


def iv_atm(ativo="PETR4", vencimento=None):
    """IV implicita da serie mais perto do dinheiro, call e put separadas.

    A brapi nao tem endpoint de "IV ATM" por serie: o /analytics devolve a
    implicita de cada strike mais o underlyingPrice do dia. O ATM aqui e o
    strike de menor distancia do preco do papel, por lado.
    """
    d, erro = _buscar("/analytics", underlying=ativo,
                      expirationDate=vencimento, limit=500)
    if erro:
        return None, erro
    itens = d.get("analytics") or []
    if not itens:
        return None, f"/analytics veio vazio para {ativo} {vencimento}"

    preco = d.get("underlyingPrice")
    for it in itens:                        # a doc poe o preco em cada item
        if preco is None:
            preco = it.get("underlyingPrice")
    if preco is None:
        return None, "sem underlyingPrice na resposta"
    preco = float(preco)

    saida = {"ativo": ativo, "vencimento": vencimento,
             "data_do_dado": d.get("date"), "preco_subjacente": round(preco, 2),
             "series": len(itens)}
    for lado in ("call", "put"):
        cand = [it for it in itens
                if (it.get("side") or "").lower() == lado
                and it.get("impliedVolatility") is not None
                and it.get("strike") is not None]
        if not cand:
            saida[lado] = None
            continue
        melhor = min(cand, key=lambda it: abs(float(it["strike"]) - preco))
        saida[lado] = {
            "symbol": melhor.get("symbol"),
            "strike": round(float(melhor["strike"]), 2),
            "iv_pct": _pct(melhor["impliedVolatility"]),
            "delta": melhor.get("delta"),
            "preco_opcao": melhor.get("optionPrice"),
            "confianca": melhor.get("confidence"),
            "motivo_nulo": melhor.get("nullReason"),
            # Os dois parametros que explicam a divergencia call/put: a
            # Black-Scholes desconta o dividendo do preco a termo, entao um
            # dividend yield exagerado joga a IV da call para cima e a da put
            # para baixo, exatamente o que apareceu no PETR4.
            "dividend_yield": melhor.get("dividendYield"),
            "juro_livre": melhor.get("riskFreeRate"),
            "anos_ate_vencer": melhor.get("timeToExpirationYears"),
            "modelo": melhor.get("model"),
            "fonte_preco": melhor.get("priceSource"),
        }
    ivs = [saida[l]["iv_pct"] for l in ("call", "put")
           if saida.get(l) and saida[l]["iv_pct"] is not None]
    saida["iv_atm_media_pct"] = round(sum(ivs) / len(ivs), 2) if ivs else None

    # Conferencia de sanidade: no mesmo strike e no mesmo vencimento, a
    # implicita da call e da put tem que ser praticamente igual (paridade
    # put-call). Se divergirem muito, o numero nao serve para decidir — o
    # fechamento de uma das pernas esta velho ou o modelo errou o dividendo.
    # Em 05/12/2026 o PETR4 deu 39,26% na call contra 19,58% na put no strike
    # 41,69: 19,7 pontos de diferenca. Por isso esta linha existe.
    if saida.get("call") and saida.get("put"):
        a, b = saida["call"]["iv_pct"], saida["put"]["iv_pct"]
        if a is not None and b is not None:
            saida["divergencia_call_put_pp"] = round(abs(a - b), 2)
            saida["paridade_ok"] = abs(a - b) <= 3.0

    # O sorriso em volta do dinheiro, para dizer se a divergencia e um ponto
    # solto ou e sistematica em toda a serie.
    perto = sorted(
        [it for it in itens if it.get("impliedVolatility") is not None
         and it.get("strike") is not None],
        key=lambda it: abs(float(it["strike"]) - preco))[:12]
    saida["sorriso"] = sorted(
        [{"strike": round(float(it["strike"]), 2),
          "lado": (it.get("side") or "")[:1],
          "iv_pct": _pct(it["impliedVolatility"]),
          "volume": it.get("volume"),
          "aberto": it.get("openInterest"),
          "ultimo_negocio": it.get("lastTradeDate")} for it in perto],
        key=lambda x: (x["strike"], x["lado"]))
    return saida, None


def iv_rank(ativo="PETR4"):
    """IV de 30 dias contra a janela de 52 semanas, como a brapi define.

    Definicao da propria doc, que NAO e universal e por isso precisa ser
    conferida contra o opcoes.net.br:
      iv      = implicita no dinheiro para 30 dias corridos, anualizada em 365
      high/low= maior e menor MEDIANA DE 3 PREGOES na janela (nao o extremo)
      ivRank  = (iv - low) / (high - low), limitado de 0 a 1
      ivPercentile = fatia dos pregoes da janela com IV menor que a de hoje
    Vem nulo com menos de 180 pregoes na janela; o campo reason diz o motivo.
    """
    d, erro = _buscar("/iv-rank", underlying=ativo)
    if erro:
        return None, erro
    res = (d.get("results") or [])
    if not res:
        return None, f"/iv-rank veio vazio para {ativo}"
    r = res[0]
    return {"ativo": r.get("underlying"), "data_do_dado": r.get("date"),
            "iv_30d_pct": _pct(r.get("iv")),
            "iv_rank": _pct(r.get("ivRank")),          # 0-1 -> 0-100
            "iv_percentil": _pct(r.get("ivPercentile")),
            "maxima_pct": _pct(r.get("high")),
            "minima_pct": _pct(r.get("low")),
            "janela_inicio": r.get("windowStart"),
            "janela_pregoes": r.get("windowDays"),
            "motivo_nulo": r.get("reason")}, None


def sondar(ativo="PETR4", vencimento_alvo=None):
    """Roda a sonda inteira e devolve um dicionario com tudo e os erros."""
    saida = {"ativo": ativo, "erros": []}

    lista, erro = vencimentos(ativo)
    if erro:
        saida["erros"].append(erro)
    saida["vencimentos"] = lista
    venc = escolher_vencimento(lista or [], alvo=vencimento_alvo)
    saida["vencimento_usado"] = venc

    if venc:
        atm, erro = iv_atm(ativo, venc)
        if erro:
            saida["erros"].append(erro)
        saida["atm"] = atm
    else:
        saida["erros"].append("nenhum vencimento disponivel")
        saida["atm"] = None

    rank, erro = iv_rank(ativo)
    if erro:
        saida["erros"].append(erro)
    saida["rank"] = rank
    return saida
