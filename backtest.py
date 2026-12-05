# -*- coding: utf-8 -*-
"""Backtest do metodo: o sinal do scanner previa alguma coisa?

Em vez de esperar o banco encher, reconstroi o sinal como ele TERIA sido em
cada data passada e mede o retorno dos dias seguintes.

Tres cuidados contra enganar a si mesmo:

1. SEM OLHAR O FUTURO. O semanal e mapeado para a ultima semana JA FECHADA,
   nunca a semana corrente (que so termina depois da data em questao). Isso
   deixa o backtest levemente mais conservador que o scanner ao vivo, que usa
   a semana parcial — diferenca registrada de proposito.

2. RETORNO PELO FECHAMENTO AJUSTADO. Os indicadores usam o preco sem ajuste,
   para bater com o Profit; o RESULTADO usa o ajustado, senao todo papel que
   paga dividendo aparece pior do que foi.

3. SEMPRE CONTRA UMA LINHA DE BASE. Em mercado de alta qualquer sinal de
   compra parece bom. O que importa e a diferenca entre o sinal e a media de
   todos os ativos no mesmo dia.

Vies conhecido e NAO corrigido: a lista de ativos e a de hoje. Quem quebrou ou
saiu da bolsa nao esta nela, entao o resultado e otimista. Levar em conta.
"""
import numpy as np
import pandas as pd

import indicadores as ind

HORIZONTES = (5, 10, 20)


def _semanal_para_diario(serie_sem, idx_diario):
    """Mapeia uma serie semanal para datas diarias SEM olhar o futuro.

    Cada dia recebe o valor da ultima semana ja encerrada antes dele.
    """
    deslocada = serie_sem.shift(1)          # so semana fechada
    return deslocada.reindex(idx_diario, method="ffill")


def classificar_serie(d):
    """Mesma regra de app.classificar, vetorizada. Manter as duas em sincronia."""
    d_comp = d["hilo_d"] == 1
    s_comp = d["hilo_s"] == 1
    tend = d["adx"] >= 20
    fr_ok = (d["fr20d"] > 0) & (d["fr60d"] > 0) & (d["fr20s"] > 0) & (d["fr60s"] > 0)
    virou = d["virou"]

    return pd.Series(np.select(
        [~tend,
         virou & d_comp & s_comp,
         virou & d_comp,
         d_comp & s_comp & fr_ok,
         d_comp & s_comp,
         s_comp & ~d_comp,
         virou & ~d_comp],
        ["LATERAL", "VIROU COMPRA", "VIROU COMPRA SO DIARIO", "COMPRA",
         "COMPRA FRACA", "AGUARDAR", "VIROU VENDA"],
        default="VENDA"), index=d.index)


def serie_do_ativo(df, df_ref, ativo, grupo):
    """Devolve um DataFrame com o sinal e o retorno futuro de cada data."""
    df = df.dropna(subset=["Close"])
    if len(df) < 260:
        return None
    h, l, c = df["High"], df["Low"], df["Close"]
    aj = df["Adj Close"] if "Adj Close" in df else c

    d = pd.DataFrame(index=df.index)
    d["preco"] = c
    d["atr_pct"] = ind.atr(h, l, c, 14) / c * 100
    d["ifr"] = ind.ifr(c, 9)
    d["adx"] = ind.adx(h, l, c, 14, 14)
    tend_d, _, _ = ind.hilo(h, l, c, 5)
    d["hilo_d"] = tend_d
    d["virou"] = tend_d.ne(tend_d.shift(1)) & tend_d.shift(1).notna()
    d["acima_ma200"] = c > c.rolling(200).mean()

    ref = df_ref["Close"].reindex(c.index).ffill()
    d["fr20d"] = ind.forca_relativa(c, ref, 20)
    d["fr60d"] = ind.forca_relativa(c, ref, 60)

    sem = ind.para_semanal(df)
    sem_ref = ind.para_semanal(df_ref)
    hs, ls, cs = sem["High"], sem["Low"], sem["Close"]
    tend_s, _, _ = ind.hilo(hs, ls, cs, 5)
    refs = sem_ref["Close"].reindex(cs.index).ffill()
    d["hilo_s"] = _semanal_para_diario(tend_s, d.index)
    d["fr20s"] = _semanal_para_diario(ind.forca_relativa(cs, refs, 20), d.index)
    d["fr60s"] = _semanal_para_diario(ind.forca_relativa(cs, refs, 60), d.index)

    d = d.dropna(subset=["adx", "hilo_s", "fr60d", "fr60s"])
    if d.empty:
        return None
    d["sinal"] = classificar_serie(d)

    # retorno futuro pelo fechamento AJUSTADO
    a = aj.reindex(d.index)
    for n in HORIZONTES:
        d[f"r{n}"] = (a.shift(-n) / a - 1) * 100

    d["ativo"] = ativo
    d["grupo"] = grupo
    return d.reset_index().rename(columns={"index": "data", "Date": "data"})


def consolidar(partes):
    """Junta tudo e calcula o excesso sobre a media do dia (linha de base)."""
    t = pd.concat(partes, ignore_index=True)
    for n in HORIZONTES:
        base = t.groupby(["grupo", "data"])[f"r{n}"].transform("mean")
        t[f"e{n}"] = t[f"r{n}"] - base      # excesso sobre o dia
    return t


def resumir(t, grupo=None):
    """Linhas compactas de resultado por sinal."""
    if grupo:
        t = t[t["grupo"] == grupo]
    linhas = []
    for sinal, g in t.groupby("sinal"):
        p = [f"{sinal}|n={len(g)}"]
        for n in HORIZONTES:
            r, e = g[f"r{n}"].dropna(), g[f"e{n}"].dropna()
            if len(r) < 30:
                continue
            p.append(f"r{n}={r.mean():+.2f}%|acerto{n}={100*(r>0).mean():.0f}%"
                     f"|excesso{n}={e.mean():+.2f}%")
        linhas.append(" ".join(p))
    return sorted(linhas)


def resumir_por_adx(t, sinais):
    """O filtro de ADX ajuda? Compara faixas, so nos sinais de compra."""
    t = t[t["sinal"].isin(sinais)].copy()
    t["faixa"] = pd.cut(t["adx"], [0, 20, 25, 30, 200],
                        labels=["<20", "20-25", "25-30", ">30"])
    linhas = []
    for faixa, g in t.groupby("faixa", observed=True):
        r = g["r20"].dropna()
        e = g["e20"].dropna()
        if len(r) < 30:
            continue
        linhas.append(f"ADX{faixa}|n={len(r)}|r20={r.mean():+.2f}%"
                      f"|acerto={100*(r>0).mean():.0f}%|excesso={e.mean():+.2f}%")
    return linhas


def resumir_por_amplitude(t, sinais):
    """O sinal presta em mercado fraco? Usa a amplitude do proprio dia."""
    amp = t.groupby(["grupo", "data"])["acima_ma200"].transform("mean") * 100
    t = t.assign(amp=amp)
    t = t[t["sinal"].isin(sinais)]
    t = t.assign(faixa=pd.cut(t["amp"], [0, 30, 50, 70, 101],
                              labels=["<30", "30-50", "50-70", ">70"]))
    linhas = []
    for faixa, g in t.groupby("faixa", observed=True):
        r = g["r20"].dropna()
        e = g["e20"].dropna()
        if len(r) < 30:
            continue
        linhas.append(f"AMP{faixa}|n={len(r)}|r20={r.mean():+.2f}%"
                      f"|acerto={100*(r>0).mean():.0f}%|excesso={e.mean():+.2f}%")
    return linhas


def resumir_por_ano(t, sinais):
    """O achado se repete fora do ano eleitoral?

    2026 teve eleicao no Brasil e mexeu muito com o mercado. Se um padrao so
    aparece em 2026, e daquele ano, nao do metodo.
    """
    t = t[t["sinal"].isin(sinais)].copy()
    t["ano"] = pd.to_datetime(t["data"]).dt.year
    linhas = []
    for (grupo, ano), g in t.groupby(["grupo", "ano"]):
        r, e = g["r20"].dropna(), g["e20"].dropna()
        if len(r) < 100:
            continue
        linhas.append(f"{grupo}|{ano}|n={len(r)}|r20={r.mean():+.2f}%"
                      f"|acerto={100*(r>0).mean():.0f}%|excesso={e.mean():+.2f}%")
    return linhas


def resumir_amplitude_por_ano(t, sinais):
    """A regra da amplitude vale em todo ano, ou so em um?"""
    amp = t.groupby(["grupo", "data"])["acima_ma200"].transform("mean") * 100
    t = t.assign(amp=amp)
    t = t[t["sinal"].isin(sinais)].copy()
    t["ano"] = pd.to_datetime(t["data"]).dt.year
    t["faixa"] = np.where(t["amp"] >= 50, "amp>=50", "amp<50")
    linhas = []
    for (ano, faixa), g in t.groupby(["ano", "faixa"]):
        r, e = g["r20"].dropna(), g["e20"].dropna()
        if len(r) < 100:
            continue
        linhas.append(f"{ano}|{faixa}|n={len(r)}|r20={r.mean():+.2f}%"
                      f"|acerto={100*(r>0).mean():.0f}%|excesso={e.mean():+.2f}%")
    return sorted(linhas)


def resumir_adx_por_ano(t, sinais):
    """O corte de ADX em 30 vale fora de 2026?"""
    t = t[t["sinal"].isin(sinais)].copy()
    t["ano"] = pd.to_datetime(t["data"]).dt.year
    t["faixa"] = np.where(t["adx"] >= 30, "adx>=30", "adx<30")
    linhas = []
    for (ano, faixa), g in t.groupby(["ano", "faixa"]):
        r, e = g["r20"].dropna(), g["e20"].dropna()
        if len(r) < 100:
            continue
        linhas.append(f"{ano}|{faixa}|n={len(r)}|r20={r.mean():+.2f}%"
                      f"|excesso={e.mean():+.2f}%")
    return sorted(linhas)
