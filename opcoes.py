# -*- coding: utf-8 -*-
"""Camada de opcoes do scanner: vencimento, movimento esperado, rank de
volatilidade realizada e a estrutura que cabe em cada regime.

O que esta aqui e calculavel sozinho. O que NAO esta e precisa do Andre:
IV Rank e premio real (ficam atras do login do opcoes.net.br) e a analise
fundamentalista. O Vol Rank abaixo e da volatilidade REALIZADA — e primo do
IV Rank, nao substituto.
"""
from datetime import date, timedelta

# Papeis da B3 com serie de opcoes liquida o bastante para estrutura de
# 2 a 4 pernas. Fora desta lista, a sugestao nao e publicada: spread largo
# come o ganho inteiro de uma estrutura montada em quatro pontas.
COM_OPCOES = {
    "PETR4", "VALE3", "BOVA11", "BBAS3", "ITUB4", "BBDC4", "B3SA3", "ABEV3",
    "MGLU3", "WEGE3", "SUZB3", "PRIO3", "CSNA3", "GGBR4", "LREN3", "RENT3",
    "BBSE3", "CMIG4", "ELET3", "EQTL3", "USIM5", "COGN3", "AZUL4", "ASAI3",
}

# Letra da serie na B3: A-L sao calls (jan-dez), M-X sao puts.
LETRA_CALL = "ABCDEFGHIJKL"
LETRA_PUT = "MNOPQRSTUVWX"


def terceira_sexta(ano, mes):
    """Vencimento padrao de opcoes na B3."""
    d = date(ano, mes, 1)
    # weekday(): segunda=0 ... sexta=4
    primeira = d + timedelta(days=(4 - d.weekday()) % 7)
    return primeira + timedelta(days=14)


def proximo_vencimento(hoje=None, minimo_dias=20):
    """A primeira serie com pelo menos `minimo_dias` corridos.

    O Andre opera 20 a 45 dias. A serie do mes corrente costuma estar curta
    demais na segunda metade do mes, entao pula para a seguinte.
    """
    hoje = hoje or date.today()
    ano, mes = hoje.year, hoje.month
    for _ in range(4):
        v = terceira_sexta(ano, mes)
        if (v - hoje).days >= minimo_dias:
            return v
        mes += 1
        if mes > 12:
            mes, ano = 1, ano + 1
    return terceira_sexta(ano, mes)


def vol_anualizada(atr_pct):
    """ATR diario em % -> volatilidade anualizada aproximada.

    O ATR mede a amplitude media do dia; o desvio padrao e menor. O divisor
    1,25 e a conversao usada no material. 252 pregoes no ano.
    """
    return atr_pct / 1.25 * (252 ** 0.5)


def movimento_esperado(preco, atr_pct, dias_corridos):
    """Quanto o papel tende a andar, em reais, ate o vencimento (1 desvio)."""
    vol = vol_anualizada(atr_pct) / 100.0
    return preco * vol * ((dias_corridos / 365.0) ** 0.5)


def ler_vol_rank(vr):
    if vr is None:
        return "-"
    if vr >= 80:
        return "muito alta"
    if vr >= 60:
        return "alta"
    if vr >= 40:
        return "normal"
    if vr >= 20:
        return "baixa"
    return "muito baixa"


def _arred(v, passo):
    return round(v / passo) * passo


def passo_strike(preco):
    """Espacamento tipico entre strikes na B3, pelo nivel do preco."""
    if preco < 5:
        return 0.25
    if preco < 20:
        return 0.50
    if preco < 50:
        return 1.00
    if preco < 120:
        return 2.00
    return 5.00


def sugerir(r, venc=None, hoje=None):
    """Devolve a sugestao de estrutura para um ativo, ou None.

    Regras, na ordem:
    - fora da lista de liquidez -> nao sugere
    - ATR acima de 8% ao dia -> nao sugere (volatilidade extrema)
    - LATERAL  -> Iron Condor, assimetrico conforme o vies
    - VENDA    -> trava de baixa com call (credito)
    - COMPRA   -> venda de put em suporte / trava de alta
    - o resto  -> aguardar
    """
    if r.get("grupo") != "B3" or r.get("ativo") not in COM_OPCOES:
        return None
    atr_pct = r.get("atr_pct") or 0
    if atr_pct > 8:
        return {"estrategia": "EVITAR",
                "motivo": f"ATR de {atr_pct:.1f}% ao dia — volatilidade extrema"}

    hoje = hoje or date.today()
    venc = venc or proximo_vencimento(hoje)
    dias = (venc - hoje).days
    preco = r["preco"]
    mov = movimento_esperado(preco, atr_pct, dias)
    passo = passo_strike(preco)
    sinal = r.get("sinal", "")
    alta = r.get("acima_ma200") and r.get("acima_ema20")

    s = {"vencimento": venc.isoformat(), "dias": dias,
         "mov_esperado": round(mov, 2),
         "mov_pct": round(mov / preco * 100, 1),
         "letra_call": LETRA_CALL[venc.month - 1],
         "letra_put": LETRA_PUT[venc.month - 1]}

    if sinal == "LATERAL":
        # O vies desloca o CENTRO do condor; as duas asas ficam a mesma
        # distancia dele. Escalar um lado e encolher o outro deixa a perna
        # longe sem premio nenhum.
        centro = preco + (0.30 * mov if alta else -0.30 * mov)
        vp = _arred(centro - 0.90 * mov, passo)
        vc = _arred(centro + 0.90 * mov, passo)
        s.update(estrategia="IRON CONDOR",
                 pernas=f"vende put {vp:g} / compra put {vp - 2 * passo:g} · "
                        f"vende call {vc:g} / compra call {vc + 2 * passo:g}",
                 largura=round(2 * passo, 2),
                 credito_min=round(2 * passo / 3, 2),
                 motivo="ADX baixo nos dois tempos: faixa, nao tendencia. "
                        "Centro deslocado " + ("para cima" if alta else "para baixo"))
    elif sinal in ("VENDA", "VIROU VENDA"):
        vc = _arred(preco + 0.65 * mov, passo)
        s.update(estrategia="TRAVA DE BAIXA COM CALL",
                 pernas=f"vende call {vc:g} / compra call {vc + 2 * passo:g}",
                 largura=round(2 * passo, 2),
                 credito_min=round(2 * passo / 3, 2),
                 motivo="tendencia de baixa; a credito nao precisa de nova queda, "
                        "basta nao subir forte")
    elif sinal in ("COMPRA", "VIROU COMPRA"):
        vp = _arred(preco - 0.75 * mov, passo)
        s.update(estrategia="VENDA DE PUT / TRAVA DE ALTA",
                 pernas=f"vende put {vp:g} (trava: compra put {vp - 2 * passo:g})",
                 largura=round(2 * passo, 2),
                 credito_min=round(2 * passo / 3, 2),
                 motivo="tendencia de alta confirmada; so vender put de acao "
                        "que aceito ter pelo strike")
    else:
        s.update(estrategia="AGUARDAR",
                 motivo=f"sinal {sinal or '?'} nao define vies")
    return s


AVISO = ("Strikes e credito minimo saem de conta, nao de cotacao de opcao. "
         "Confirme IV Rank e premio real no opcoes.net.br antes de montar: "
         "sem IV alta, estrutura de credito nao compensa. Um strike mais "
         "perto do preco rende bem mais premio e tem bem mais chance de ser "
         "testado — a escolha e sua.")
