# -*- coding: utf-8 -*-
"""Scanner diario — B3, EUA e cripto.

Calcula os mesmos indicadores do painel 'Medias Andre' (ATR, HiLo, ADX,
IFR 9 e forca relativa) no diario e no semanal, e classifica cada ativo.

Endpoints:
  /        tabela em HTML
  /json    mesmos dados em JSON
  /ping    acorda o servico
"""
import math
import os
import threading
import time as _tempo
import time
import traceback
from datetime import datetime, timezone, timedelta

import pandas as pd
import yfinance as yf
from flask import Flask, jsonify, request

import diagnostico as diag
import indicadores as ind
import tickers as tk
import opcoes as op
import backtest as bt
import brapi

app = Flask(__name__)

VALIDADE_HORAS = 6
CACHE = {"dados": None, "quando": None, "rodando": False, "erro": None,
         "vazio_em": None, "reserva": False}
# Quanto esperar antes de tentar de novo depois de uma rodada que nao trouxe
# nada. Sem isso vira moto-continuo: a pagina recarrega a cada 20s, cada
# recarga dispara uma rodada nova, cada rodada bate ~174 vezes no Yahoo — e e
# justamente isso que mantem o bloqueio 429 de pe. Visto em 05/12/2026.
ESPERA_VAZIO = timedelta(minutes=10)
# Duas descargas ao mesmo tempo se estrangulam: o yfinance serializa o
# cookie/crumb num lock interno, entao a segunda fica na fila e estoura o
# prazo sem baixar nada. Foi o que aconteceu a noite de 05/12 — o backtest
# (5 anos, 164 ativos, RODAR_BACKTEST=1) sobe junto com o scanner a cada
# reinicio e come a fila inteira. Agora so uma descarga por vez.
BAIXA_LOCK = threading.Lock()
# E so uma thread de recalculo: sem isso, duas visitas simultaneas viam
# rodando=False ao mesmo tempo e cada uma abria a sua.
INICIO_LOCK = threading.Lock()
# Onde o recalculo esta agora. Serve para a pagina de espera parar de so
# dizer "Calculando..." quando a fonte de dados trava: em 05/12/2026 o
# Yahoo passou a responder 429 (limite de requisicoes) para o IP do Render
# e o recalculo ficou 75 minutos pendurado sem nenhuma pista no log.
PROG = {"etapa": "", "inicio": None, "baixados": 0, "total": 0}
# Depois disso o recalculo desiste e usa o que ja baixou, em vez de ficar
# preso para sempre numa fonte que nao responde.
LIMITE_MIN = 12
FUSO = timezone(timedelta(hours=-3))  # horario de Brasilia

# ------------------------------------------------- filtro de amplitude
# Veio do backtest de 05/12/2026: 146.631 observacoes, fev/2023 a dez/2026.
# Sinal de compra com amplitude abaixo de 50% (papeis do grupo acima da
# propria MA200) teve excesso NEGATIVO em tres dos quatro anos: -1,28% em
# 2023, -3,51% em 2025 e -1,44% em 2026. Acima de 50% foi positivo nos
# quatro anos (+0,04%, +0,80%, +0,68%, +1,03%).
#
# Foi a UNICA regra que sobreviveu a quebra por ano, inclusive ao ano
# eleitoral. O corte de ADX em 30 NAO sobreviveu (era 2024 carregando o
# agregado sozinho) e por isso segue no painel como informacao, nunca como
# filtro.
#
# O scanner nao muda a classificacao: ele MARCA e avisa. A decisao e do Andre.
LIMITE_AMPLITUDE = 50.0

# Exatamente os sinais que entraram na amostra do backtest. "COMPRA FRACA"
# ficou fora de proposito: nao foi medida, entao nao recebe o selo.
SINAIS_COMPRA = ("VIROU COMPRA", "VIROU COMPRA SO DIARIO", "COMPRA")

REGRA_AMPLITUDE = (
    "Backtest de 05/12/2026, 146.631 observacoes (fev/2023 a dez/2026): "
    "sinal de compra com amplitude abaixo de 50% teve excesso NEGATIVO em "
    "tres dos quatro anos (-1,28% em 2023, -3,51% em 2025, -1,44% em 2026), "
    "contra positivo nos quatro anos acima de 50%. O scanner nao muda a "
    "classificacao do sinal — so marca que ele nasceu em ambiente ruim.")


# ----------------------------------------------------------------- coleta
LOTE = 10          # papeis por lote
PRAZO_LOTE = 75    # segundos que um lote pode levar antes de ser abandonado


def _lote(simbolos, periodo):
    """Um lote so, com prazo proprio. Nunca levanta excecao, nunca pendura.

    O prazo e cobrado AQUI, numa thread a parte, porque o timeout do
    yfinance nao cobre o caminho que travou em 05/12/2026: quando o Yahoo
    responde 429, cada requisicao cai no re-fetch de cookie/crumb, e esse
    trecho e serializado por um lock interno com timeout proprio de 30s.
    Vinte papeis em fila nesse estado passam de 20 minutos — foi o que
    aconteceu, com zero papel baixado. Thread abandonada e daemon: morre
    quando o processo morre.
    """
    caixa = {}

    def _trabalho():
        try:
            caixa["dados"] = yf.download(
                simbolos, period=periodo, interval="1d",
                auto_adjust=False, progress=False, group_by="ticker",
                threads=False, timeout=20,
            )
        except Exception as e:
            caixa["erro"] = repr(e)[:160]

    t = threading.Thread(target=_trabalho, daemon=True)
    t.start()
    t.join(PRAZO_LOTE)
    if t.is_alive():
        print(f"BAIXA lote abandonado por prazo ({len(simbolos)} papeis, "
              f"{PRAZO_LOTE}s)", flush=True)
        return {}
    if "erro" in caixa:
        print(f"BAIXA lote falhou ({len(simbolos)} papeis): {caixa['erro']}",
              flush=True)
        return {}
    dados = caixa.get("dados")
    if dados is None:
        return {}
    saida = {}
    for s in simbolos:
        try:
            df = dados[s] if isinstance(dados.columns, pd.MultiIndex) else dados
            df = df.dropna(subset=["Close"])
            if len(df) >= 210:
                saida[s] = df
        except Exception:
            continue
    return saida


def baixar(simbolos, periodo="2y", com_prazo=True):
    """Baixa OHLC diario em lotes. auto_adjust=False para bater com o Profit.

    Em lotes de 10, sequencial, por um motivo so: dar ao recalculo um ponto
    de controle a cada 10 papeis. O yfinance faz UMA requisicao por papel de
    qualquer jeito (o lote nao junta pedidos, so limita a concorrencia), e o
    pool dele e limitado pelo numero de nucleos, nao pelo tamanho da lista —
    ou seja, o lote nao reduz o total de requisicoes nem era 118 de uma vez.
    O que ele garante e que um trecho travado custa 10 papeis e 75 segundos,
    nao o grupo inteiro e tempo indefinido.
    """
    with BAIXA_LOCK:
        return _baixar_lotes(simbolos, periodo, com_prazo)


def _baixar_lotes(simbolos, periodo, com_prazo):
    """Lotes em serie. So entra aqui com a trava de descarga na mao."""
    saida = {}
    inicio = datetime.now(FUSO)
    for i in range(0, len(simbolos), LOTE):
        if com_prazo and (datetime.now(FUSO) - inicio
                          > timedelta(minutes=LIMITE_MIN)):
            print(f"BAIXA prazo de {LIMITE_MIN} min estourou: segue com "
                  f"{len(saida)} de {len(simbolos)} papeis", flush=True)
            PROG["etapa"] = "prazo estourou, usando o que deu"
            break
        pedaco = simbolos[i:i + LOTE]
        saida.update(_lote(pedaco, periodo))
        PROG["baixados"] = len(saida)
        print(f"BAIXA {len(saida)}/{len(simbolos)} ({PROG['etapa']})",
              flush=True)
    return saida


# ------------------------------------------------------------- calculo
def medir(df, df_ref):
    """Calcula o painel para um ativo, no diario e no semanal."""
    h, l, c = df["High"], df["Low"], df["Close"]
    r = {}

    r["preco"] = float(c.iloc[-1])
    r["data"] = str(c.index[-1].date())  # data do candle usado
    r["var_dia"] = float((c.iloc[-1] / c.iloc[-2] - 1) * 100) if len(c) > 1 else 0.0

    a = ind.atr(h, l, c, 14)
    r["atr"] = float(a.iloc[-1])
    r["atr_pct"] = float(a.iloc[-1] / c.iloc[-1] * 100)
    r["stop"] = round(float(a.iloc[-1]) * 1.5, 2)
    # Volatilidade realizada por fechamento em 40 pregoes. Substitui a conta
    # pelo ATR, que tinha dois vieses conferidos em 05/12/2026 contra as
    # cadeias reais de ITUB4, WEGE3, BOVA11 e VALE3:
    #   1) o ATR usa TRUE range, que inclui o gap de abertura, entao e sempre
    #      maior que a amplitude do dia;
    #   2) 14 pregoes olham para tras um periodo curto — depois de um susto a
    #      leitura fica inflada, bem quando o premio costuma estar melhor.
    # Nos quatro papeis a implicita deu 0,90 a 0,98 da realizada pelo ATR,
    # media 0,93: desvio sistematico, nao mercado barato. Com fechamento em
    # 40 pregoes (janela parecida com a vida da opcao) a razao vai para ~1,00.
    ret = (c / c.shift(1)).apply(lambda x: None if x <= 0 else math.log(x)).dropna()
    r["vol40"] = (round(float(ret.iloc[-40:].std() * (252 ** 0.5) * 100), 1)
                  if len(ret) >= 40 else None)

    # Onde a volatilidade realizada de hoje esta em relacao aos ultimos 12
    # meses dela mesma. NAO e IV Rank (esse so existe na opcao), mas responde
    # a mesma pergunta: esta cara ou barata para o padrao deste papel.
    atrp = (a / c * 100).dropna()
    if len(atrp) >= 60:
        janela = atrp.iloc[-252:]
        r["vol_rank"] = round(float((janela < atrp.iloc[-1]).mean() * 100), 0)
    else:
        r["vol_rank"] = None

    r["ifr"] = float(ind.ifr(c, 9).iloc[-1])
    r["adx"] = float(ind.adx(h, l, c, 14, 14).iloc[-1])

    t, _, gat = ind.hilo(h, l, c, 5)
    r["hilo_d"] = "Comprador" if t.iloc[-1] == 1 else "Vendedor"
    r["gatilho"] = round(float(gat.iloc[-1]), 2)
    r["virou_hoje"] = bool(len(t) > 1 and t.iloc[-1] != t.iloc[-2])

    # medias
    r["acima_ema20"] = bool(c.iloc[-1] > c.ewm(span=20, adjust=False).mean().iloc[-1])
    r["acima_ma200"] = bool(len(c) >= 200 and c.iloc[-1] > c.rolling(200).mean().iloc[-1])

    # forca relativa diaria
    ref = df_ref["Close"].reindex(c.index).ffill()
    r["fr20d"] = float(ind.forca_relativa(c, ref, 20).iloc[-1])
    r["fr60d"] = float(ind.forca_relativa(c, ref, 60).iloc[-1])

    # semanal
    sem = ind.para_semanal(df)
    sem_ref = ind.para_semanal(df_ref)
    hs, ls, cs = sem["High"], sem["Low"], sem["Close"]
    ts, _, _ = ind.hilo(hs, ls, cs, 5)
    r["hilo_s"] = "Comprador" if ts.iloc[-1] == 1 else "Vendedor"
    r["adx_s"] = float(ind.adx(hs, ls, cs, 14, 14).iloc[-1])
    r["atr_s_pct"] = float(ind.atr(hs, ls, cs, 14).iloc[-1] / cs.iloc[-1] * 100)
    refs = sem_ref["Close"].reindex(cs.index).ffill()
    r["fr20s"] = float(ind.forca_relativa(cs, refs, 20).iloc[-1])
    r["fr60s"] = float(ind.forca_relativa(cs, refs, 60).iloc[-1])
    return r


def classificar(r):
    """Aplica as regras do metodo e devolve (sinal, nota para ordenacao)."""
    d_comp = r["hilo_d"] == "Comprador"
    s_comp = r["hilo_s"] == "Comprador"
    tend = r["adx"] >= 20
    fr_ok = r["fr20d"] > 0 and r["fr60d"] > 0 and r["fr20s"] > 0 and r["fr60s"] > 0

    if not tend:
        return "LATERAL", 10 + r["adx"]
    if r["virou_hoje"] and d_comp and s_comp:
        return "VIROU COMPRA", 900 + r["adx"]
    if r["virou_hoje"] and d_comp:
        # Virou no diario, mas o semanal ainda esta vendedor: e repique dentro
        # de tendencia de baixa, nao comeco de alta. Antes caia em "VENDA" e
        # sumia da lista — foi o que escondeu a virada dos bancos em 26/11.
        return "VIROU COMPRA SO DIARIO", 700 + r["adx"]
    if d_comp and s_comp and fr_ok:
        return "COMPRA", 800 + (r["fr20d"] + r["fr60d"]) / 2
    if d_comp and s_comp:
        return "COMPRA FRACA", 600 + (r["fr20d"] + r["fr60d"]) / 2
    if s_comp and not d_comp:
        return "AGUARDAR", 400 + r["fr60s"]
    if r["virou_hoje"] and not d_comp:
        return "VIROU VENDA", 200
    return "VENDA", 100 + r["fr60s"]


def rodar():
    """Baixa tudo e monta a lista final. Roda em thread separada."""
    linhas = []
    grupos = [
        ("B3", tk.B3, ".SA", tk.B3_REF, tk.B3_REF_NOME),
        ("EUA", tk.EUA, "", tk.EUA_REF, tk.EUA_REF_NOME),
        ("CRIPTO", tk.CRIPTO, "", tk.CRIPTO_REF, tk.CRIPTO_REF_NOME),
    ]
    for grupo, lista, sufixo, ref_sym, ref_nome in grupos:
        simbolos = [t + sufixo for t in lista]
        PROG["etapa"] = grupo
        PROG["total"] = len(simbolos) + 1
        baixados = baixar(list(dict.fromkeys(simbolos + [ref_sym])))
        if ref_sym not in baixados:
            continue
        df_ref = baixados[ref_sym]
        for nome, sym in zip(lista, simbolos):
            if sym not in baixados:
                continue
            try:
                r = medir(baixados[sym], df_ref)
            except Exception:
                continue
            r["ativo"] = nome
            r["grupo"] = grupo
            r["referencia"] = ref_nome
            r["sinal"], r["nota"] = classificar(r)
            r["tradingview"] = link_tv(nome, grupo)
            r["opcoes"] = op.sugerir(r)
            linhas.append(r)
    linhas.sort(key=lambda x: -x["nota"])
    # Depois de classificar tudo: a amplitude e do GRUPO, entao so da para
    # marcar quando a lista inteira existe.
    marcar_amplitude(linhas)
    return linhas


def atualizar():
    CACHE["rodando"] = True
    CACHE["erro"] = None
    PROG["inicio"] = datetime.now(FUSO)
    PROG["etapa"] = "comecando"
    PROG["baixados"] = 0
    try:
        novos = rodar()
        if novos:
            CACHE["dados"] = novos
            CACHE["quando"] = datetime.now(FUSO)
            CACHE["vazio_em"] = None
            CACHE["reserva"] = False
            _registrar_resumo(novos)
        else:
            # Rodada vazia nao apaga o retrato anterior: dado velho rotulado
            # como velho vale mais que tela em branco.
            CACHE["vazio_em"] = datetime.now(FUSO)
            print("RESUMO rodada vazia — fonte provavelmente bloqueada; "
                  f"nova tentativa em {ESPERA_VAZIO.seconds // 60} min",
                  flush=True)
            if not CACHE["dados"]:
                reserva = ler_snapshot()
                if reserva:
                    CACHE["dados"] = reserva
                    CACHE["quando"] = datetime.now(FUSO)
                    CACHE["reserva"] = True
    except Exception:
        CACHE["erro"] = traceback.format_exc()[-800:]
        print("RESUMO_ERRO " + CACHE["erro"][-400:].replace("\n", " | "), flush=True)
    finally:
        CACHE["rodando"] = False
        PROG["etapa"] = "parado"
        PROG["inicio"] = None


# ------------------------------------------------------------- historico
# O log do Render guarda ~7 dias e so registra viradas, entao nao da para
# medir a eficiencia do metodo. Cada rodada grava o retrato inteiro dos 168
# ativos no Supabase, com a data do CANDLE como chave (nao a data da rodada).
# Duplicata e ignorada: a primeira gravacao daquele pregao vale.
SUPA_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPA_KEY = os.environ.get("SUPABASE_KEY", "")

CAMPOS_HIST = ("ativo", "grupo", "sinal", "preco", "var_dia", "atr_pct",
               "vol40", "nota",
               "adx", "adx_s", "ifr", "fr20d", "fr60d", "fr20s", "fr60s",
               "acima_ma200", "acima_ema20", "hilo_d", "hilo_s", "virou_hoje")


def _registrar_resumo(linhas):
    """Escreve no log do servidor a data do dado e as viradas.

    O log e o unico canal que sempre funciona: o WebFetch do Claude falha na
    checagem de robots enquanto o servico do plano gratuito acorda, e isso
    derruba tanto a leitura manual quanto a tarefa diaria.
    """
    import json as _json
    resumo = datas_do_dado(linhas)
    print("RESUMO datas " + _json.dumps(resumo, default=str), flush=True)
    print("RESUMO amplitude " + _json.dumps(amplitude(linhas), default=str),
          flush=True)
    filtro = resumo_filtro_amplitude(linhas)
    print("RESUMO filtro_amplitude " + _json.dumps(
        {"limite_pct": filtro["limite_pct"],
         "por_grupo": filtro["por_grupo"]}, default=str), flush=True)
    def _ficha(d):
        """Uma linha com tudo que o metodo pede para julgar o sinal."""
        return (f'{d["ativo"]}|{d["grupo"]}|{d["sinal"]}|{d["preco"]:.2f}'
                f'|var{d["var_dia"]:+.1f}|atr{d["atr_pct"]:.1f}'
                f'|adx{d["adx"]:.0f}|adxs{d["adx_s"]:.0f}|ifr{d["ifr"]:.0f}'
                f'|fr20d{d["fr20d"]:+.1f}|fr60d{d["fr60d"]:+.1f}'
                f'|fr60s{d["fr60s"]:+.1f}'
                f'|ma200{"S" if d["acima_ma200"] else "N"}'
                f'|ema20{"S" if d["acima_ema20"] else "N"}'
                f'|elef{"S" if abs(d["var_dia"]) >= 1.2 * d["atr_pct"] else "N"}')

    viradas = [d for d in linhas if d["sinal"].startswith("VIROU")]
    print(f"RESUMO total={len(linhas)} viradas={len(viradas)}", flush=True)
    for d in viradas[:40]:
        print("RESUMO virada " + _ficha(d), flush=True)
    compras = [d for d in linhas
               if d["sinal"] in ("COMPRA", "COMPRA FRACA")][:20]
    print(f"RESUMO compras={len(compras)}", flush=True)
    for d in compras:
        print("RESUMO compra " + _ficha(d), flush=True)
    # Retrato completo, compacto, para o historico. O log e o unico canal
    # que funciona dos dois lados: o Render escreve e o Claude le.
    def _csv(d):
        return (f'{d["ativo"]};{d["grupo"]};{d["sinal"]};{d["data"]};'
                f'{d["preco"]:.2f};{d["var_dia"]:.2f};{d["atr_pct"]:.2f};'
                f'{d["adx"]:.0f};{d["adx_s"]:.0f};{d["ifr"]:.0f};'
                f'{d["fr20d"]:.1f};{d["fr60d"]:.1f};'
                f'{d["fr20s"]:.1f};{d["fr60s"]:.1f};'
                f'{1 if d["acima_ma200"] else 0};{1 if d["acima_ema20"] else 0};'
                f'{d["hilo_d"][0]};{d["hilo_s"][0]};'
                f'{1 if d["virou_hoje"] else 0};'
                f'{"" if d.get("vol_rank") is None else int(d["vol_rank"])}')

    campos = ("ativo;grupo;sinal;data;preco;var;atr;adx;adxs;ifr;"
              "fr20d;fr60d;fr20s;fr60s;ma200;ema20;hd;hs;virou;volrank")
    print(f"DUMP campos {campos}", flush=True)
    print(f"DUMP total {len(linhas)}", flush=True)
    for i in range(0, len(linhas), 28):
        bloco = "|".join(_csv(d) for d in linhas[i:i + 28])
        print(f"DUMP {i // 28} {bloco}", flush=True)

    for g in ("BBAS3", "PETR4", "VALE3", "AAPL", "BTC-USD"):
        for d in linhas:
            if d["ativo"] == g:
                print(f'RESUMO amostra {g} preco={d["preco"]:.2f} '
                      f'var={d["var_dia"]:+.2f}% data={d["data"]} '
                      f'vol40={d.get("vol40")} '
                      f'amp={d.get("amplitude_grupo")} '
                      f'suspeita={d.get("compra_suspeita")}', flush=True)
                break


def fresco():
    if not CACHE["dados"] or not CACHE["quando"]:
        return False
    return (datetime.now(FUSO) - CACHE["quando"]) < timedelta(hours=VALIDADE_HORAS)


def em_espera():
    """Minutos que faltam para poder tentar de novo. 0 se pode tentar agora."""
    if not CACHE["vazio_em"]:
        return 0
    falta = ESPERA_VAZIO - (datetime.now(FUSO) - CACHE["vazio_em"])
    return max(0, round(falta.total_seconds() / 60, 1))


def garantir(forcar=False):
    """Devolve True se ha dados prontos; senao dispara o calculo em segundo plano.

    Respeita a espera depois de uma rodada vazia, para nao realimentar o
    bloqueio da fonte. `forcar=1` ignora a espera, de proposito: e o botao
    de emergencia do Andre.
    """
    pronto = fresco()
    if pronto and not CACHE["reserva"] and not forcar:
        return True
    with INICIO_LOCK:
        if CACHE["rodando"] or (em_espera() and not forcar):
            return pronto
        CACHE["rodando"] = True
        threading.Thread(target=atualizar, daemon=True).start()
    return pronto


# ------------------------------------------------------------ tradingview
# Sem ID de layout: o link abre no grafico padrao do usuario logado,
# que ja carrega os indicadores dele. Com ID, o TradingView recusa o acesso.


def link_tv(ativo, grupo):
    if grupo == "B3":
        simbolo = "BMFBOVESPA:" + ativo
    elif grupo == "CRIPTO":
        simbolo = "CRYPTO:" + ativo.replace("-USD", "") + "USD"
    else:
        simbolo = ativo
    return f"https://br.tradingview.com/chart/?symbol={simbolo.replace(':', '%3A')}"


# ----------------------------------------------------------------- saida
COR = {
    "VIROU COMPRA": "#3b82f6", "VIROU COMPRA SO DIARIO": "#60a5fa", "COMPRA": "#22c55e", "COMPRA FRACA": "#84cc16",
    "AGUARDAR": "#eab308", "LATERAL": "#9ca3af", "VIROU VENDA": "#f97316",
    "VENDA": "#ef4444",
}


def cel(v, casas=1, pct=True):
    cor = "#22c55e" if v >= 0 else "#ef4444"
    return f'<td style="color:{cor}">{v:+.{casas}f}{"%" if pct else ""}</td>'


def ler_snapshot():
    """Ultimo retrato gravado no Supabase, para quando o Yahoo recusar.

    O scanner ja grava o retrato inteiro a cada rodada boa. Quando a fonte
    de cotacoes bloqueia o IP do Render — aconteceu a noite toda em
    05/12/2026 — nao ha motivo para mostrar tela em branco: o retrato do
    ultimo pregao e exatamente o dado certo com o mercado fechado.

    Devolve [] se nao der. O que volta vem rotulado: `de_reserva` em cada
    linha, para a pagina avisar de onde veio.
    """
    if not SUPA_URL or not SUPA_KEY:
        return []
    try:
        import requests
        r = requests.get(
            f"{SUPA_URL}/rest/v1/scanner_snapshot"
            "?select=*&order=gravado_em.desc,data_dado.desc&limit=400",
            headers={"apikey": SUPA_KEY, "Authorization": f"Bearer {SUPA_KEY}"},
            timeout=(4, 12))
        if r.status_code >= 300:
            print(f"RESERVA HTTP {r.status_code} {r.text[:150]}", flush=True)
            return []
        brutos = r.json()
    except Exception as e:
        print(f"RESERVA falhou: {repr(e)[:150]}", flush=True)
        return []
    if not brutos:
        return []
    # So a gravacao mais recente. Uma linha por ativo, a primeira que vier.
    recente = brutos[0].get("gravado_em")
    vistos, linhas = set(), []
    for b in brutos:
        if b.get("gravado_em") != recente or b.get("ativo") in vistos:
            continue
        vistos.add(b["ativo"])
        d = dict(b)
        d["data"] = b.get("data_dado")
        d["referencia"] = {"B3": "IBOV", "EUA": "SPX"}.get(b.get("grupo"), "BTC")
        for campo in ("preco", "var_dia", "atr_pct", "adx", "adx_s", "ifr",
                      "fr20d", "fr60d", "fr20s", "fr60s", "vol_rank", "vol40",
                      "nota"):
            try:
                d[campo] = float(b[campo]) if b.get(campo) is not None else None
            except (TypeError, ValueError):
                d[campo] = None
        d["nota"] = d.get("nota") or 0.0
        d["tradingview"] = link_tv(d["ativo"], d.get("grupo", ""))
        d["opcoes"] = op.sugerir(d)
        d["de_reserva"] = True
        linhas.append(d)
    linhas.sort(key=lambda x: -x["nota"])
    try:
        marcar_amplitude(linhas)
    except Exception:
        pass
    print(f"RESERVA retrato de {linhas[0]['data']} com {len(linhas)} ativos",
          flush=True)
    return linhas


def _minutos():
    """Quantos minutos o recalculo esta rodando. None se nao esta."""
    if not PROG["inicio"]:
        return None
    return round((datetime.now(FUSO) - PROG["inicio"]).total_seconds() / 60, 1)


def faixa_reserva():
    """Avisa, em vermelho, que a tela esta mostrando retrato guardado."""
    if not CACHE["reserva"] or not CACHE["dados"]:
        return ""
    # O retrato tem datas diferentes por grupo (a B3 fecha antes da bolsa
    # americana), entao mostra a da B3, que e a que interessa aqui.
    b3 = [d.get("data") for d in CACHE["dados"] if d.get("grupo") == "B3"]
    data = (b3 or [CACHE["dados"][0].get("data", "?")])[0]
    return ('<div class=aviso style="background:#2a1414;border-color:#5a2626;'
            f'color:#f5b5b5"><b>Dado de reserva.</b> A fonte de cotacoes esta '
            f'recusando o servidor, entao esta tela mostra o retrato guardado '
            f'do pregao de <b>{data}</b>, nao o de agora. O scanner continua '
            f'tentando atualizar sozinho. '
            f'<a href="?forcar=1" style="color:#8ab4ff">tentar agora</a></div>')


def texto_espera():
    """O que dizer na pagina de espera. Mostra a etapa e o tempo.

    Sem isso a pagina diz "Calculando..." para sempre quando a fonte de
    dados trava, e nao da para distinguir lentidao de travamento.
    """
    m = _minutos()
    if m is None:
        falta = em_espera()
        if falta:
            return (f'A ultima tentativa nao trouxe nenhum papel — a fonte de '
                    f'cotacoes esta recusando o servidor. Proxima tentativa em '
                    f'<b>{falta:.0f} min</b>. '
                    f'<a href="?forcar=1" style="color:#8ab4ff">tentar agora</a>')
        return "Comecando o calculo."
    base = (f'Etapa: <b>{PROG["etapa"]}</b> — {PROG["baixados"]} de '
            f'{PROG["total"]} papeis, ha {m:.0f} min.')
    if m > LIMITE_MIN:
        base += (f' <span style="color:#eab308">Passou do normal (3 a 5 min). '
                 f'A fonte de cotacoes pode estar limitando o servidor.</span>')
    return base


@app.route("/robots.txt")
def robots():
    return "User-agent: *\nAllow: /\n", 200, {"Content-Type": "text/plain"}


@app.route("/ping")
def ping():
    garantir()
    return jsonify(pronto=fresco(), rodando=CACHE["rodando"],
                   quando=CACHE["quando"].isoformat() if CACHE["quando"] else None,
                   etapa=PROG["etapa"], baixados=PROG["baixados"],
                   total=PROG["total"], minutos=_minutos(),
                   espera_min=em_espera())


def _ler_amplitude(pct):
    if pct >= 70:
        return "esticado"
    if pct >= 50:
        return "saudavel"
    if pct >= 30:
        return "fraco"
    if pct >= 20:
        return "muito fraco"
    return "capitulacao"


def amplitude(linhas):
    """Quantos papeis estao acima da propria media de 200 dias, por grupo.

    E o item 1 do roteiro do Andre, que ate agora ficava sem resposta: o
    ambiente nao se le so pelo indice, que e puxado por meia duzia de gigantes,
    mas por quantos participantes estao do lado certo.

    E tambem o parente mais proximo do NUPL que existe em bolsa. O NUPL mede
    que fatia do mercado esta no lucro, usando o custo de cada moeda gravado na
    blockchain. Em acao esse dado nao existe, entao o substituto possivel e
    contar quantos papeis estao acima do proprio custo de longo prazo.
    """
    por_grupo = {}
    for d in linhas:
        if "acima_ma200" not in d:
            continue
        acc = por_grupo.setdefault(d.get("grupo", "?"), {"acima": 0, "total": 0})
        acc["total"] += 1
        if d["acima_ma200"]:
            acc["acima"] += 1
    saida = {}
    for g, acc in por_grupo.items():
        if acc["total"]:
            pct = 100.0 * acc["acima"] / acc["total"]
            saida[g] = {"acima": acc["acima"], "total": acc["total"],
                        "pct": round(pct, 1), "leitura": _ler_amplitude(pct)}
    return saida


def marcar_amplitude(linhas):
    """Marca os sinais de compra nascidos em amplitude fraca.

    Nao reclassifica nada: acrescenta tres campos em cada ativo
    (amplitude_grupo, compra_suspeita, aviso_amplitude) para a pagina e o
    /json mostrarem o aviso. Ver LIMITE_AMPLITUDE para a origem do numero.
    """
    amp = amplitude(linhas)
    for d in linhas:
        info = amp.get(d.get("grupo"))
        pct = info["pct"] if info else None
        d["amplitude_grupo"] = pct
        suspeito = bool(pct is not None and pct < LIMITE_AMPLITUDE
                        and d.get("sinal") in SINAIS_COMPRA)
        d["compra_suspeita"] = suspeito
        if suspeito:
            d["aviso_amplitude"] = (
                f'Amplitude do grupo {d.get("grupo")} em {pct:.0f}% '
                f'(abaixo de {LIMITE_AMPLITUDE:.0f}%). ' + REGRA_AMPLITUDE)
        else:
            d["aviso_amplitude"] = None
    return amp


def resumo_filtro_amplitude(linhas):
    """O que o /json publica sobre o filtro, e o que vai para o log."""
    amp = amplitude(linhas)
    grupos = {}
    for g, info in amp.items():
        suspeitas = sum(1 for d in linhas
                        if d.get("grupo") == g and d.get("compra_suspeita"))
        grupos[g] = {"amplitude_pct": info["pct"],
                     "leitura": info["leitura"],
                     "abaixo_do_limite": info["pct"] < LIMITE_AMPLITUDE,
                     "compras_suspeitas": suspeitas}
    return {"limite_pct": LIMITE_AMPLITUDE,
            "sinais_marcados": list(SINAIS_COMPRA),
            "regra": REGRA_AMPLITUDE,
            "muda_a_classificacao": False,
            "por_grupo": grupos}


def datas_do_dado(linhas):
    """Resume a data do ultimo candle por grupo.

    O relogio do servidor nao diz nada sobre a idade do DADO: a fonte pode
    entregar um candle de dias atras e o calculo roda normalmente. Esta funcao
    expoe isso, para o scanner nunca mais publicar dado velho como se fosse de
    hoje.
    """
    por_grupo = {}
    for d in linhas:
        g = d.get("grupo", "?")
        dt = d.get("data")
        if dt:
            por_grupo.setdefault(g, {}).setdefault(dt, 0)
            por_grupo[g][dt] += 1
    resumo = {}
    for g, contagem in por_grupo.items():
        mais_comum = max(contagem.items(), key=lambda kv: kv[1])[0]
        resumo[g] = {"data": mais_comum, "ativos": contagem[mais_comum],
                     "divergentes": sum(v for k, v in contagem.items() if k != mais_comum)}
    return resumo


@app.route("/diagnostico")
def rota_diagnostico():
    """Sonda as fontes de dados de dentro do Render. So para depuracao."""
    return jsonify(diag.rodar_tudo())


COR_ESTRAT = {
    "IRON CONDOR": "#eab308",
    "TRAVA DE BAIXA COM CALL": "#ef4444",
    "VENDA DE PUT / TRAVA DE ALTA": "#22c55e",
    "AGUARDAR": "#9ca3af",
    "EVITAR": "#6b7280",
}

NAV = ('<div class=nav><a href="/">Todos</a><a href="/?grupo=B3">B3</a>'
       '<a href="/?grupo=EUA">EUA</a><a href="/?grupo=CRIPTO">Cripto</a>'
       '<a href="/opcoes"><b>Opcoes B3</b></a><a href="/json">JSON</a>'
       '<a href="/?forcar=1">Recalcular</a></div>')


def banner_amplitude(dados):
    """Faixa de aviso quando algum grupo mostrado esta abaixo do limite.

    Texto deixa claro de onde vem a regra e que ela nao reclassifica nada:
    o scanner avisa, o Andre decide.
    """
    filtro = resumo_filtro_amplitude(dados)
    fracos = [(g, i) for g, i in sorted(filtro["por_grupo"].items())
              if i["abaixo_do_limite"]]
    if not fracos:
        return ""
    partes = [f'<b>{g}</b> em {i["amplitude_pct"]:.0f}% ({i["leitura"]}) — '
              f'{i["compras_suspeitas"]} sinal(is) de compra marcado(s)'
              for g, i in fracos]
    return ('<div class=aviso><b>&#9888; Compra suspeita por amplitude:</b> '
            + ' · '.join(partes)
            + '<br>' + REGRA_AMPLITUDE
            + ' Marcados: ' + ', '.join(SINAIS_COMPRA)
            + '. "COMPRA FRACA" nao entrou na amostra do backtest, '
            'por isso nao recebe o selo.</div>')


def _cor_vol(vr):
    if vr is None:
        return "#6b6b75"
    if vr >= 80:
        return "#22c55e"
    if vr >= 60:
        return "#84cc16"
    if vr >= 40:
        return "#9ca3af"
    return "#ef4444"


BT = {"rodando": False, "fim": None}


def _rodar_backtest():
    """Reconstroi o sinal em cada data passada e mede o que veio depois.

    Escreve o resultado no log, que e o canal confiavel. Roda sob demanda:
    baixa 5 anos de 168 ativos e nao cabe no ciclo normal do scanner.
    """
    import traceback
    BT["rodando"] = True
    # Espera o scanner terminar a primeira rodada. O backtest baixa 5 anos de
    # 164 ativos e, se os dois descarregam juntos, o scanner e quem perde — e
    # e o scanner que o Andre usa todo dia.
    for _ in range(90):
        if CACHE["dados"]:
            break
        _tempo.sleep(10)
    try:
        partes = []
        grupos = [("B3", tk.B3, ".SA", tk.B3_REF), ("EUA", tk.EUA, "", tk.EUA_REF)]
        for grupo, lista, sufixo, ref_sym in grupos:
            simbolos = [t + sufixo for t in lista]
            baixados = baixar(list(dict.fromkeys(simbolos + [ref_sym])),
                              periodo="5y", com_prazo=False)
            if ref_sym not in baixados:
                print(f"BT sem referencia para {grupo}", flush=True)
                continue
            df_ref = baixados[ref_sym]
            for nome, sym in zip(lista, simbolos):
                if sym not in baixados:
                    continue
                try:
                    d = bt.serie_do_ativo(baixados[sym], df_ref, nome, grupo)
                except Exception as e:
                    print(f"BT falhou {nome}: {repr(e)[:120]}", flush=True)
                    continue
                if d is not None:
                    partes.append(d)
            print(f"BT {grupo}: {len(partes)} series ate agora", flush=True)

        if not partes:
            print("BT nada para consolidar", flush=True)
            return
        t = bt.consolidar(partes)
        print(f"BT total linhas={len(t)} de {t['data'].min().date()} "
              f"a {t['data'].max().date()}", flush=True)
        for g in ("B3", "EUA"):
            for linha in bt.resumir(t, g):
                print(f"BT {g} {linha}", flush=True)
        # Mesma lista que o filtro da pagina usa, para os dois nao
        # divergirem: o selo tem que marcar o que o backtest mediu.
        compras = list(SINAIS_COMPRA)
        for linha in bt.resumir_por_adx(t, compras):
            print(f"BT ADX {linha}", flush=True)
        for linha in bt.resumir_por_amplitude(t, compras):
            print(f"BT AMP {linha}", flush=True)
        for linha in bt.resumir_por_ano(t, compras):
            print(f"BT ANO {linha}", flush=True)
        for linha in bt.resumir_amplitude_por_ano(t, compras):
            print(f"BT AMPANO {linha}", flush=True)
        for linha in bt.resumir_adx_por_ano(t, compras):
            print(f"BT ADXANO {linha}", flush=True)
        BT["fim"] = datetime.now(FUSO).isoformat()
        print("BT FIM", flush=True)
    except Exception:
        print("BT ERRO " + traceback.format_exc()[-500:].replace("\n", " | "), flush=True)
    finally:
        BT["rodando"] = False


@app.route("/backtest")
def pagina_backtest():
    if request.args.get("rodar") == "1" and not BT["rodando"]:
        threading.Thread(target=_rodar_backtest, daemon=True).start()
    return jsonify(rodando=BT["rodando"], ultimo_fim=BT["fim"],
                   como="resultado sai no log do Render com prefixo BT")


# ------------------------------------------------------------- IV lida fora
# O Render nao alcanca o navegador do Andre, entao quem le o opcoes.net.br e o
# Claude, sob demanda, gravando em scanner_iv no Supabase. Aqui o scanner so
# LE. A leitura nunca pode travar a pagina: timeout curto, cache e, em
# qualquer falha, a pagina segue sem IV em vez de quebrar.
IV_CACHE = {"dados": {}, "quando": None}
IV_VALIDADE = timedelta(minutes=10)


def ler_iv():
    """Devolve {ativo: linha} do Supabase, ou {} se nao der."""
    agora = datetime.now(FUSO)
    if IV_CACHE["quando"] and agora - IV_CACHE["quando"] < IV_VALIDADE:
        return IV_CACHE["dados"]
    if not SUPA_URL or not SUPA_KEY:
        return IV_CACHE["dados"]
    try:
        import requests
        r = requests.get(
            f"{SUPA_URL}/rest/v1/scanner_iv?select=*",
            headers={"apikey": SUPA_KEY, "Authorization": f"Bearer {SUPA_KEY}"},
            timeout=(4, 8))
        if r.status_code < 300:
            IV_CACHE["dados"] = {x["ativo"]: x for x in r.json()}
            IV_CACHE["quando"] = agora
            print(f"IV lida: {len(IV_CACHE['dados'])} ativos", flush=True)
        else:
            print(f"IV HTTP {r.status_code} {r.text[:150]}", flush=True)
    except Exception as e:
        print(f"IV falhou: {repr(e)[:150]}", flush=True)
    return IV_CACHE["dados"]


def veredito_iv(linha, iv_minima):
    """Junta a regua do Andre (IV Rank) com a conta do scanner (vol40).

    A regua que vale e a do opcoes.net.br, que e a da metodologia dele:
    IV Rank acima de 80 favorece vender, abaixo de 20 favorece comprar.
    A IV minima do scanner entra como segunda checagem, porque IV Rank alto
    num papel de volatilidade alta ainda pode nao pagar o risco.
    """
    if not linha:
        return None, "#6b6b75", "sem IV lida"
    rk = linha.get("iv_rank_call")
    iv = linha.get("iv_call")
    if rk is None:
        return None, "#6b6b75", "IV Rank ausente"
    rk = float(rk)
    if rk >= 80:
        if iv is not None and iv_minima and float(iv) < iv_minima:
            return "CUIDADO", "#eab308", (
                f"IV Rank {rk:.0f} pede venda, mas a implicita ({float(iv):.1f}%) "
                f"esta abaixo da minima do scanner ({iv_minima:.1f}%)")
        return "VENDER", "#22c55e", f"IV Rank {rk:.0f} — premio caro"
    if rk <= 20:
        return "COMPRAR", "#3b82f6", f"IV Rank {rk:.0f} — premio barato"
    return "NEUTRO", "#9ca3af", f"IV Rank {rk:.0f} — meio da faixa"


ESTR_CACHE = {"dados": {}, "quando": None}


def ler_estrutura():
    """Devolve {ativo: linha} de scanner_estrutura, ou {} se nao der.

    Mesma regra do ler_iv: timeout curto, cache de 10 min e, em qualquer
    falha, a pagina segue sem as estruturas em vez de quebrar.
    """
    agora = datetime.now(FUSO)
    if ESTR_CACHE["quando"] and agora - ESTR_CACHE["quando"] < IV_VALIDADE:
        return ESTR_CACHE["dados"]
    if not SUPA_URL or not SUPA_KEY:
        return ESTR_CACHE["dados"]
    try:
        import requests
        r = requests.get(
            f"{SUPA_URL}/rest/v1/scanner_estrutura?select=*",
            headers={"apikey": SUPA_KEY, "Authorization": f"Bearer {SUPA_KEY}"},
            timeout=(4, 8))
        if r.status_code < 300:
            ESTR_CACHE["dados"] = {x["ativo"]: x for x in r.json()}
            ESTR_CACHE["quando"] = agora
            print(f"ESTR lida: {len(ESTR_CACHE['dados'])} ativos", flush=True)
        else:
            print(f"ESTR HTTP {r.status_code} {r.text[:150]}", flush=True)
    except Exception as e:
        print(f"ESTR falhou: {repr(e)[:150]}", flush=True)
    return ESTR_CACHE["dados"]


def _f(v, casas=2):
    """Numero do Supabase (vem como texto) para string, ou travessao."""
    try:
        return format(float(v), f".{casas}f")
    except (TypeError, ValueError):
        return "—"


def bloco_estruturas(ests):
    """Tabela de strikes REAIS lidos do opcoes.net.br.

    Diferente da tabela de cima, que mostra REGIOES-ALVO calculadas pelo
    movimento esperado. Aqui os strikes existem de verdade e o credito e o
    que o book estava pagando. ic_pct e o credito como fracao da largura da
    asa: abaixo de 33% a trava nao paga o risco.
    """
    if not ests:
        return ('<div class=aviso style="background:#141420;border-color:#26263a;'
                'color:#9ab">Nenhuma estrutura real carregada. Peca no chat '
                '<b>"atualiza as estruturas"</b> para eu ler a cadeia no '
                'opcoes.net.br e gravar os strikes aqui.</div>')
    linhas = []
    for a in sorted(ests, key=lambda k: -(ests[k].get("ic_pct") or 0)):
        e = ests[a]
        pct = e.get("ic_pct")
        cp = "#22c55e" if (pct or 0) >= 33 else "#ef4444"
        dentro = e.get("ic_dentro")
        cd = "#22c55e" if (dentro or 0) >= 70 else "#eab308" if (dentro or 0) >= 60 else "#ef4444"
        tpct = e.get("tb_pct")
        ct = "#22c55e" if (tpct or 0) >= 33 else "#ef4444"
        be_b = _f(float(e["ic_put"]) - float(e["ic_credito"])) if e.get("ic_put") and e.get("ic_credito") else "—"
        be_a = _f(float(e["ic_call"]) + float(e["ic_credito"])) if e.get("ic_call") and e.get("ic_credito") else "—"
        linhas.append(
            f'<tr><td><b>{a}</b></td><td>{_f(e.get("spot"))}</td>'
            f'<td>{_f(e.get("ic_put"))} / {_f(e.get("ic_call"))}</td>'
            f'<td>{_f(e.get("ic_largura"))}</td>'
            f'<td style="color:#22c55e;font-weight:600">{_f(e.get("ic_credito"))}</td>'
            f'<td style="color:{cp};font-weight:600">{"—" if pct is None else str(pct) + "%"}</td>'
            f'<td style="color:#ef4444">{_f(e.get("ic_perda"))}</td>'
            f'<td class=g>{be_b} a {be_a}</td>'
            f'<td style="color:{cd};font-weight:600">{"—" if dentro is None else str(dentro) + "%"}</td>'
            f'<td>{_f(e.get("tb_vende"))} / {_f(e.get("tb_compra"))}</td>'
            f'<td style="color:#22c55e">{_f(e.get("tb_credito"))}</td>'
            f'<td style="color:{ct};font-weight:600">{"—" if tpct is None else str(tpct) + "%"}</td></tr>')
    venc = next((e.get("vencimento") for e in ests.values() if e.get("vencimento")), None)
    dt = max((e.get("data_dado") or "") for e in ests.values())
    cab = ("Ativo|Spot|Condor: put / call|Asa|Credito|% da asa|Perda max|"
           "Breakeven|Dentro|Trava baixa: vende / compra|Credito|% da asa").split("|")
    return f"""<h2 style="font-size:16px;margin:26px 0 2px">Estruturas com strikes reais</h2>
<div class=sub>Lidas da cadeia do opcoes.net.br — vencimento {venc or "?"} ·
pregao {dt} · {len(ests)} papeis. 1 contrato = 1 acao na B3.</div>
<div class=wrap><table><tr>{''.join(f'<th>{h}</th>' for h in cab)}</tr>
{''.join(linhas)}</table></div>
<div class=sub style="margin-top:10px"><b>% da asa</b> e o credito dividido
pela largura da asa. Regra do material: abaixo de <b>33%</b> a trava nao paga
o risco — voce arrisca 2 para ganhar 1 ou menos. <b>Dentro</b> e a chance
estimada de o preco terminar entre os strikes vendidos; abaixo de 70% um
condor de credito baixo tem esperanca negativa. Verde nas duas colunas ao
mesmo tempo e o unico caso que vale montar.</div>"""


@app.route("/opcoes")
def pagina_opcoes():
    """Sugestao de estrutura por ativo da B3 com serie liquida."""
    garantir()
    if not CACHE["dados"]:
        return f"""<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=20>
<body style="background:#0b0b0f;color:#e8e8ea;font-family:system-ui;padding:40px">
<h2>Calculando...</h2><p>{texto_espera()}</p>
<p style="color:#9ab">A pagina recarrega sozinha a cada 20 segundos.</p>
</body>""", 202

    ivs = ler_iv()
    ests = ler_estrutura()
    dados = [d for d in CACHE["dados"] if d.get("opcoes")]
    ordem = {"IRON CONDOR": 0, "TRAVA DE BAIXA COM CALL": 1,
             "VENDA DE PUT / TRAVA DE ALTA": 2, "AGUARDAR": 8, "EVITAR": 9}
    dados.sort(key=lambda d: (ordem.get(d["opcoes"]["estrategia"], 5),
                              -(d.get("vol_rank") or 0)))
    if request.args.get("formato") == "json":
        return jsonify(aviso=op.AVISO, iv_lidos=len(ivs),
                       estruturas=ests, ativos=[
            {"ativo": d["ativo"], "preco": d["preco"], "sinal": d["sinal"],
             "vol_rank": d.get("vol_rank"), "atr_pct": round(d["atr_pct"], 2),
             "iv": ivs.get(d["ativo"]),
             "veredito": veredito_iv(ivs.get(d["ativo"]),
                                     d["opcoes"].get("iv_minima"))[0],
             **d["opcoes"]} for d in dados])

    linhas = []
    for d in dados:
        o = d["opcoes"]
        e = o["estrategia"]
        ce = COR_ESTRAT.get(e, "#9ca3af")
        vr = d.get("vol_rank")
        cs = COR.get(d["sinal"], "#9ca3af")
        li = ivs.get(d["ativo"])
        vd, cvd, pq = veredito_iv(li, o.get("iv_minima"))
        ivtxt = "—" if not li or li.get("iv_call") is None else f'{float(li["iv_call"]):.1f}%'
        rktxt = "—" if not li or li.get("iv_rank_call") is None else f'{float(li["iv_rank_call"]):.0f}'
        linhas.append(
            f'<tr><td><a href="{d["tradingview"]}" target=_blank><b>{d["ativo"]}</b></a></td>'
            f'<td>{d["preco"]:.2f}</td>'
            f'<td style="background:{cs}22;color:{cs};font-weight:600">{d["sinal"]}</td>'
            f'<td style="color:{_cor_vol(vr)};font-weight:600">'
            f'{"-" if vr is None else int(vr)}</td>'
            f'<td class=g>{op.ler_vol_rank(vr)}</td>'
            f'<td>{d["atr_pct"]:.1f}%</td>'
            f'<td style="background:{ce}22;color:{ce};font-weight:600">{e}</td>'
            f'<td>{o.get("pernas", "—")}</td>'
            f'<td>{(str(o["vol_real"]) + "%") if o.get("vol_real") else "—"}</td>'
            f'<td style="color:#eab308;font-weight:600">'
            f'{(str(o["iv_minima"]) + "%") if o.get("iv_minima") else "—"}</td>'
            f'<td>{ivtxt}</td>'
            f'<td style="font-weight:600">{rktxt}</td>'
            f'<td style="background:{cvd}22;color:{cvd};font-weight:600" '
            f'title="{pq}">{vd or "—"}</td>'
            f'<td>{("±" + format(o["mov_esperado"], ".2f") + " (" + format(o["mov_pct"], ".1f") + "%)") if o.get("mov_esperado") else "—"}</td>'
            f'<td class=g>{o["motivo"]}</td></tr>')

    venc = next((d["opcoes"].get("vencimento") for d in dados
                 if d["opcoes"].get("vencimento")), None)
    dias = next((d["opcoes"].get("dias") for d in dados
                 if d["opcoes"].get("dias")), None)
    letras = next((f'{d["opcoes"]["letra_call"]} (call) / {d["opcoes"]["letra_put"]} (put)'
                   for d in dados if d["opcoes"].get("letra_call")), "—")
    cabv = (f'{venc[8:10]}/{venc[5:7]}/{venc[:4]} — {dias} dias · letras {letras}'
            if venc else "sem vencimento calculado")

    # A idade do DADO, nao a hora do calculo. Mesma licao de 26/11: dado
    # velho tem que aparecer como velho, senao o strike sai de um preco
    # que nao e o de agora.
    resumo = datas_do_dado([d for d in CACHE["dados"] if d["grupo"] == "B3"])
    info = resumo.get("B3")
    selo_data = (f'Ultimo candle da B3: {info["data"]}' if info
                 else "sem data de candle")

    if ivs:
        dt = max((x.get("data_dado") or "") for x in ivs.values())
        selo_iv = f"IV de {len(ivs)} papeis, pregao {dt}"
    else:
        selo_iv = "IV nao carregada (peca 'atualiza a IV' no chat)"

    cab = ("Ativo|Preco|Sinal|Vol|Rank|ATR%|Estrategia|Pernas|"
           "Vol real|IV min p/ vender|IV real|IV Rank|Veredito|"
           "Mov. esperado|Por que").split("|")
    return f"""<!doctype html><html lang=pt-br><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Opcoes B3 — Scanner</title><style>
body{{background:#0b0b0f;color:#e8e8ea;font-family:system-ui,-apple-system,sans-serif;margin:0;padding:16px}}
h1{{font-size:19px;margin:0 0 4px}} .sub{{color:#8a8a93;font-size:13px;margin-bottom:14px}}
.nav a{{color:#9ab;margin-right:14px;font-size:14px;text-decoration:none}}
.nav{{margin-bottom:12px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th{{text-align:left;padding:7px 8px;color:#8a8a93;font-weight:600;border-bottom:1px solid #26262e;
position:sticky;top:0;background:#0b0b0f;white-space:nowrap}}
td{{padding:6px 8px;border-bottom:1px solid #18181f;white-space:nowrap}}
tr:hover td{{background:#15151c}} a{{color:#8ab4ff;text-decoration:none}}
a:hover{{text-decoration:underline}} .g{{color:#6b6b75;font-size:11px}}
/* A barra de rolagem lateral fica no RODAPE da div. Sem altura maxima ela
   nasce centenas de pixels abaixo da tela e o Andre nao conseguia chegar
   nela (05/12/2026): a tabela tem 15 colunas e nao cabe na largura. Com
   max-height a barra fica sempre visivel, e o cabecalho sticky segura. */
.wrap{{overflow:auto;max-height:74vh;border:1px solid #18181f;border-radius:6px}}
.wrap::-webkit-scrollbar{{height:12px;width:12px}}
.wrap::-webkit-scrollbar-thumb{{background:#3a3a46;border-radius:6px}}
.wrap::-webkit-scrollbar-track{{background:#121218}}
.dica{{color:#6b6b75;font-size:11.5px;margin:4px 0 0}}
.aviso{{background:#1a1710;border:1px solid #3a3118;color:#d6c89a;padding:10px 12px;
border-radius:6px;margin:0 0 14px;font-size:12.5px;line-height:1.55;max-width:1100px}}
</style><body>
<h1>Opcoes B3 — vencimento {cabv}</h1>
<div class=sub>{selo_data} · {selo_iv} · {len(dados)} papeis com serie liquida ·
calculado em {CACHE["quando"].strftime("%d/%m/%Y as %H:%M")} (Brasilia)</div>
{NAV}
<div class=aviso><b>Leia antes:</b> {op.AVISO}</div>
{faixa_reserva()}
{banner_amplitude([d for d in CACHE["dados"] if d["grupo"] == "B3"])}
<div class=wrap><table><tr>{''.join(f'<th>{h}</th>' for h in cab)}</tr>
{''.join(linhas)}</table></div>
<p class=dica>Tabela larga: arraste para o lado dentro do quadro, ou segure
<b>Shift</b> e role o mouse.</p>
{bloco_estruturas(ests)}
<div class=sub style="margin-top:14px"><b>IV min p/ vender</b> e a
volatilidade realizada com 15% de margem: so vale vender se a implicita no
opcoes.net.br estiver ACIMA desse numero. Abaixo dele voce estaria vendendo
volatilidade mais barata do que a acao entrega.<br>O <b>Vol</b> e o rank da volatilidade
<b>realizada</b>: onde o ATR de hoje esta nos ultimos 12 meses do proprio papel.
Verde acima de 60 favorece vender premio. <b>Nao e IV Rank</b> — esse so existe
na opcao, confira no opcoes.net.br.</div>
</body></html>"""


@app.route("/json")
def rota_json():
    if not garantir(request.args.get("forcar") == "1"):
        return jsonify(status="calculando",
                       aviso="Aguarde cerca de 60 segundos e chame de novo.",
                       erro=CACHE["erro"]), 202
    return jsonify(status="ok",
                   calculado_em=CACHE["quando"].strftime("%d/%m/%Y %H:%M"),
                   data_do_dado=datas_do_dado(CACHE["dados"]),
                   amplitude=amplitude(CACHE["dados"]),
                   filtro_amplitude=resumo_filtro_amplitude(CACHE["dados"]),
                   total=len(CACHE["dados"]), ativos=CACHE["dados"])


@app.route("/")
def home():
    grupo = request.args.get("grupo", "").upper()
    if not garantir(request.args.get("forcar") == "1"):
        aviso = "<p>Erro na ultima tentativa.</p>" if CACHE["erro"] else ""
        return f"""<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=20>
<body style="background:#0b0b0f;color:#eee;font-family:system-ui;padding:40px">
<h2>Calculando...</h2><p>{texto_espera()}</p>
<p style="color:#9ab">A pagina recarrega sozinha a cada 20 segundos.</p>{aviso}</body>""", 202

    dados = [d for d in CACHE["dados"] if not grupo or d["grupo"] == grupo]
    linhas = []
    for d in dados:
        linhas.append(
            f'<tr><td><a href="{d["tradingview"]}" target=_blank><b>{d["ativo"]}</b></a></td><td class=g>{d["grupo"]}</td>'
            f'<td style="background:{COR[d["sinal"]]}22;color:{COR[d["sinal"]]};font-weight:600">{d["sinal"]}'
            + (f'<span class=susp title="{d["aviso_amplitude"]}"> &#9888;</span>'
               if d.get("compra_suspeita") else '') + '</td>'
            f'<td>{d["preco"]:.2f}</td>' + cel(d["var_dia"]) +
            f'<td>{d["atr_pct"]:.1f}%</td><td>{d["stop"]:.2f}</td>'
            f'<td>{d["ifr"]:.0f}</td>'
            f'<td style="color:{"#22c55e" if d["adx"]>=25 else "#eab308" if d["adx"]>=20 else "#9ca3af"}">{d["adx"]:.0f}</td>'
            + cel(d["fr20d"]) + cel(d["fr60d"]) + cel(d["fr20s"]) + cel(d["fr60s"]) +
            f'<td style="color:{"#22c55e" if d["hilo_d"]=="Comprador" else "#ef4444"}">{d["hilo_d"][:4]}</td>'
            f'<td style="color:{"#22c55e" if d["hilo_s"]=="Comprador" else "#ef4444"}">{d["hilo_s"][:4]}</td>'
            f'<td>{d["gatilho"]:.2f}</td></tr>'
        )
    resumo = datas_do_dado(dados)
    partes = []
    for g, info in sorted(resumo.items()):
        extra = f' (+{info["divergentes"]} fora)' if info["divergentes"] else ""
        partes.append(f'{g}: {info["data"]}{extra}')
    selo_data = "Ultimo candle — " + " · ".join(partes) if partes else "sem dados"

    amp = amplitude(dados)
    pa = [f'{g}: {i["acima"]}/{i["total"]} ({i["pct"]:.0f}% — {i["leitura"]})'
          for g, i in sorted(amp.items())]
    selo_amp = "Acima da MA200 — " + " · ".join(pa) if pa else ""

    cab = ("Ativo|Grupo|Sinal|Preco|Dia|ATR%|Stop|IFR|ADX|"
           "FR20d|FR60d|FR20s|FR60s|HiLo D|HiLo S|Vira em").split("|")
    return f"""<!doctype html><html lang=pt-br><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Scanner</title><style>
body{{background:#0b0b0f;color:#e8e8ea;font-family:system-ui,-apple-system,sans-serif;margin:0;padding:16px}}
h1{{font-size:19px;margin:0 0 4px}} .sub{{color:#8a8a93;font-size:13px;margin-bottom:14px}}
.nav a{{color:#9ab;margin-right:14px;font-size:14px;text-decoration:none}}
.nav{{margin-bottom:12px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th{{text-align:left;padding:7px 8px;color:#8a8a93;font-weight:600;border-bottom:1px solid #26262e;
position:sticky;top:0;background:#0b0b0f;white-space:nowrap}}
td{{padding:6px 8px;border-bottom:1px solid #18181f;white-space:nowrap}}
tr:hover td{{background:#15151c}} a{{color:#8ab4ff;text-decoration:none}} a:hover{{text-decoration:underline}} .g{{color:#6b6b75;font-size:11px}}
/* A barra de rolagem lateral fica no RODAPE da div. Sem altura maxima ela
   nasce centenas de pixels abaixo da tela e o Andre nao conseguia chegar
   nela (05/12/2026): a tabela tem 15 colunas e nao cabe na largura. Com
   max-height a barra fica sempre visivel, e o cabecalho sticky segura. */
.wrap{{overflow:auto;max-height:74vh;border:1px solid #18181f;border-radius:6px}}
.wrap::-webkit-scrollbar{{height:12px;width:12px}}
.wrap::-webkit-scrollbar-thumb{{background:#3a3a46;border-radius:6px}}
.wrap::-webkit-scrollbar-track{{background:#121218}}
.dica{{color:#6b6b75;font-size:11.5px;margin:4px 0 0}}
.susp{{color:#eab308;cursor:help}}
.aviso{{background:#1a1710;border:1px solid #3a3118;color:#d6c89a;padding:10px 12px;
border-radius:6px;margin:0 0 14px;font-size:12.5px;line-height:1.55;max-width:1100px}}
</style><body>
<h1>Scanner — B3, EUA e cripto</h1>
<div class=sub>{selo_data}</div>
<div class=sub>{selo_amp}</div>
<div class=sub>Calculado em {CACHE["quando"].strftime("%d/%m/%Y as %H:%M")} (Brasilia) · {len(dados)} ativos ·
HiLo 5 · ADX 14,14 · IFR 9 · FR contra IBOV / SPX / BTC</div>
{NAV}
{faixa_reserva()}
{banner_amplitude(dados)}
<div class=wrap><table><tr>{''.join(f'<th>{h}</th>' for h in cab)}</tr>
{''.join(linhas)}</table></div>
<p class=dica>Tabela larga: arraste para o lado dentro do quadro, ou segure
<b>Shift</b> e role o mouse.</p></body></html>"""


# -------------------------------------------------------------- sonda
# O WebFetch do Claude as vezes nao alcanca o site (o servico dorme no plano
# gratuito e a checagem de robots falha). Entao a sonda tambem escreve no log
# do servidor na partida, que e um caminho que sempre funciona.
def _sondar_e_registrar():
    try:
        import json as _json
        print("DIAGNOSTICO_INICIO", flush=True)
        for parte, valor in diag.rodar_tudo().items():
            print("DIAGNOSTICO " + parte + " " + _json.dumps(valor, default=str),
                  flush=True)
        print("DIAGNOSTICO_FIM", flush=True)
    except Exception as e:
        print("DIAGNOSTICO_ERRO " + repr(e)[:300], flush=True)


def _sondar_brapi():
    """Busca IV ATM e IV Rank do PETR4 na brapi e escreve no log.

    Roda aqui porque o ambiente local do Claude nao alcanca brapi.dev. Sem
    token a brapi so aceita PETR4, o que basta para provar o caminho antes de
    decidir sobre os R$ 139,99/mes do plano Pro.
    """
    try:
        import json as _json
        ativo = os.environ.get("BRAPI_ATIVO", "PETR4")
        alvo = os.environ.get("BRAPI_VENCIMENTO", "2027-01-15")
        print("BRAPI_INICIO " + ativo + " alvo=" + alvo, flush=True)
        d = brapi.sondar(ativo, vencimento_alvo=alvo)
        print("BRAPI vencimentos " + _json.dumps(d.get("vencimentos"),
                                                 default=str)[:400], flush=True)
        print("BRAPI usado " + str(d.get("vencimento_usado")), flush=True)
        atm = d.get("atm") or {}
        # O sorriso sai em linha propria: linha de log muito longa pode ser
        # cortada e eu perderia o resto.
        sorriso = atm.pop("sorriso", None) if isinstance(atm, dict) else None
        print("BRAPI atm " + _json.dumps(atm, default=str), flush=True)
        for it in (sorriso or []):
            print("BRAPI sorriso " + _json.dumps(it, default=str), flush=True)
        print("BRAPI rank " + _json.dumps(d.get("rank"), default=str),
              flush=True)
        for e in d.get("erros") or []:
            print("BRAPI erro " + str(e)[:400], flush=True)
        print("BRAPI_FIM", flush=True)
    except Exception as e:
        print("BRAPI_ERRO " + repr(e)[:400], flush=True)


if os.environ.get("SONDAR_BRAPI", "1") == "1":
    threading.Thread(target=_sondar_brapi, daemon=True).start()


if os.environ.get("SONDAR", "1") == "1":
    threading.Thread(target=_sondar_e_registrar, daemon=True).start()
    # O backtest tambem pode comecar na partida: e o unico jeito de dispara-lo
    # sem acesso HTTP ao site (a checagem de robots bloqueia o WebFetch).
    if os.environ.get("RODAR_BACKTEST") == "1":
        threading.Thread(target=_rodar_backtest, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
