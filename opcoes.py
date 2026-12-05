# -*- coding: utf-8 -*-
"""Camada de opcoes do scanner: vencimento, movimento esperado, volatilidade
realizada e a estrutura que cabe em cada regime.

O que esta aqui e calculavel sozinho. O que NAO esta e precisa do Andre:
a volatilidade implicita e o premio real, que ficam atras do login do
opcoes.net.br. Por isso o scanner nao diz "venda": ele diz qual e a IV MINIMA
que torna a venda defensavel, e o Andre confere.
"""
from datetime import date, timedelta

# Papeis da B3 com serie de opcoes liquida o bastante para estrutura de
# 2 a 4 pernas. Fora desta lista, a sugestao nao e publicada: spread largo
# come o ganho inteiro de uma estrutura montada em quatro pontas.
# Conferido em 05/12/2026 contra a lista de opcoes.net.br/acoes (76 papeis
# com serie de opcao). ELET3 e AZUL4 sairam: ELET3 virou AXIA3 e AZUL4 nao
# negocia mais (ambas davam 404 no Yahoo, ou seja, o scanner as descartava em
# silencio). NATU3 (ex-NTCO3), CPLE3 (ex-CPLE6), MBRF3 (BRFS3+MRFG3) e BRAV3
# entraram.
COM_OPCOES = {
    "PETR4", "VALE3", "BOVA11", "BBAS3", "ITUB4", "BBDC4", "B3SA3", "ABEV3",
    "MGLU3", "WEGE3", "SUZB3", "PRIO3", "CSNA3", "GGBR4", "LREN3", "RENT3",
    "BBSE3", "CMIG4", "AXIA3", "EQTL3", "USIM5", "COGN3", "ASAI3", "NATU3",
    "CPLE3", "MBRF3", "BRAV3", "SANB11", "EGIE3", "KLBN11", "RADL3", "RAIL3",
    "SBSP3", "TOTS3", "HYPE3", "VIVT3", "CYRE3", "EMBJ3", "CPFE3", "TIMS3",
    "GOAU4",
}

# Letra da serie na B3: A-L sao calls (jan-dez), M-X sao puts.
LETRA_CALL = "ABCDEFGHIJKL"
LETRA_PUT = "MNOPQRSTUVWX"

# Fator entre a amplitude media de um passeio aleatorio e seu desvio padrao:
# E[amplitude] = sigma * sqrt(8/pi) = 1,596 * sigma.
# A apostila usa 1,25, que superestima a volatilidade em ~28%. Conferido em
# 05/12/2026 contra a cadeia real do ITUB4: com 1,596 o movimento esperado
# que o scanner calcula (R$ 4,40 ate 15/01) bate com o que o mercado precifica
# pela implicita (R$ 4,31); com 1,25 dava R$ 5,61.
FATOR_ATR = 1.596

# Margem exigida da implicita sobre a realizada para que vender compense.
MARGEM_VENDA = 1.15

AVISO = ("Nivel-alvo e regiao, nao strike: papel que paga provento tem a grade "
         "ajustada e quebrada (o ITUB4 anda de R$ 0,25 perto do dinheiro), "
         "entao pegue o strike listado mais proximo. A coluna que decide e a "
         "IV minima: so vale vender se a implicita no opcoes.net.br estiver "
         "ACIMA dela. Vender volatilidade mais barata do que a acao entrega e "
         "assumir risco de graca — foi o caso do ITUB4 em 05/12/2026, com "
         "implicita de 28,9% contra realizada de 32,2%.")


def terceira_sexta(ano, mes):
    """Vencimento padrao de opcoes na B3."""
    d = date(ano, mes, 1)
    primeira = d + timedelta(days=(4 - d.weekday()) % 7)   # segunda=0, sexta=4
    return primeira + timedelta(days=14)


def proximo_vencimento(hoje=None, minimo_dias=20):
    """A primeira serie com pelo menos `minimo_dias` corridos.

    O Andre opera 20 a 45 dias, entao a serie do mes corrente costuma estar
    curta demais na segunda metade do mes.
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
    """ATR diario em % -> volatilidade anualizada (1 desvio), em %."""
    return atr_pct / FATOR_ATR * (252 ** 0.5)


def movimento_esperado(preco, atr_pct, dias_corridos):
    """Quanto o papel tende a andar, em reais, ate o vencimento (1 desvio)."""
    return preco * (vol_anualizada(atr_pct) / 100.0) * ((dias_corridos / 365.0) ** 0.5)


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


def _nivel(v):
    """Arredonda para 5 centavos. E um NIVEL-ALVO, nao um strike.

    Conferido em 05/12/2026: a grade real do ITUB4 anda de R$ 0,25 perto do
    dinheiro e abre para 0,50 mais longe, com strikes quebrados por causa do
    ajuste de JCP (40,12 / 40,37 / 40,62 ...). Papel que paga provento nao tem
    strike redondo, entao o scanner aponta a REGIAO e o Andre pega o strike
    listado mais proximo.
    """
    return round(v * 20) / 20


def sugerir(r, venc=None, hoje=None):
    """Devolve a sugestao de estrutura para um ativo da B3, ou None.

    Regras, na ordem:
    - fora da lista de liquidez -> nao sugere
    - ATR acima de 8% ao dia    -> EVITAR (volatilidade extrema)
    - LATERAL -> Iron Condor, centro deslocado conforme o vies
    - VENDA   -> trava de baixa com call (a credito)
    - COMPRA  -> venda de put em suporte / trava de alta
    - resto   -> aguardar
    """
    if r.get("grupo") != "B3" or r.get("ativo") not in COM_OPCOES:
        return None
    atr_pct = r.get("atr_pct") or 0
    if atr_pct > 8:
        return {"estrategia": "EVITAR",
                "vol_real": round(r.get("vol40") or vol_anualizada(atr_pct), 1),
                "motivo": f"ATR de {atr_pct:.1f}% ao dia — volatilidade extrema"}

    hoje = hoje or date.today()
    venc = venc or proximo_vencimento(hoje)
    dias = (venc - hoje).days
    preco = r["preco"]
    # vol40 (fechamento, 40 pregoes) e a medida boa; o ATR fica de reserva
    # para papel com historico curto.
    vol_real = r.get("vol40") or vol_anualizada(atr_pct)
    mov = preco * (vol_real / 100.0) * ((dias / 365.0) ** 0.5)
    sinal = r.get("sinal", "")
    alta = bool(r.get("acima_ma200")) and bool(r.get("acima_ema20"))

    # A asa fica ~1,5% do preco alem da perna vendida: perto o bastante para
    # limitar a perda, longe o bastante para sobrar premio.
    asa = max(_nivel(preco * 0.015), 0.25)

    s = {"vencimento": venc.isoformat(), "dias": dias,
         "mov_esperado": round(mov, 2),
         "mov_pct": round(mov / preco * 100, 1),
         "vol_real": round(vol_real, 1),
         "iv_minima": round(vol_real * MARGEM_VENDA, 1),
         "asa": asa,
         "letra_call": LETRA_CALL[venc.month - 1],
         "letra_put": LETRA_PUT[venc.month - 1]}

    if sinal == "LATERAL":
        centro = preco + (0.30 * mov if alta else -0.30 * mov)
        vp = _nivel(centro - 0.90 * mov)
        vc = _nivel(centro + 0.90 * mov)
        s.update(estrategia="IRON CONDOR",
                 pernas=f"put perto de {vp:.2f} · call perto de {vc:.2f} "
                        f"(asa ~{asa:.2f} alem de cada)",
                 motivo="ADX baixo nos dois tempos: faixa, nao tendencia. Centro "
                        + ("deslocado para cima" if alta else "deslocado para baixo"))
    elif sinal in ("VENDA", "VIROU VENDA"):
        vc = _nivel(preco + 0.65 * mov)
        s.update(estrategia="TRAVA DE BAIXA COM CALL",
                 pernas=f"vende call perto de {vc:.2f} · compra ~{asa:.2f} acima",
                 motivo="tendencia de baixa; a credito nao precisa de nova queda, "
                        "basta nao subir forte")
    elif sinal in ("COMPRA", "VIROU COMPRA"):
        vp = _nivel(preco - 0.75 * mov)
        s.update(estrategia="VENDA DE PUT / TRAVA DE ALTA",
                 pernas=f"vende put perto de {vp:.2f} · trava ~{asa:.2f} abaixo",
                 motivo="tendencia de alta confirmada; so vender put de acao que "
                        "aceito ter pelo strike")
    else:
        s.update(estrategia="AGUARDAR",
                 motivo=f"sinal {sinal or '?'} nao define vies")
    return s
