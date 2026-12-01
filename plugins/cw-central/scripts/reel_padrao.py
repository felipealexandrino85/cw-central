#!/usr/bin/env python3
"""Padrão do time para os reels da Cardápio Web (Felipe, 01/12/2026), aplicado no plano.json do estilo antes da montagem:

- cortes menos agressivos: pausa curta (até 0,22 s) dentro da mesma tomada não é cortada, e cada emenda ganha folga
  (0,10 s depois da última palavra, 0,04 s antes da primeira) para nenhuma palavra sair cortada;
- zoom mais leve: no máximo 1,12x (o rosto pode ficar um pouco fora do centro).

Uso: reel_padrao.py plano <pasta de trabalho>   (depois do "reel.py plano" e antes das cenas e do "montar")
Regrava plano.json e linha_do_tempo.txt (guarda plano.antes_padrao.json) e diz o que mudou.
"""
import json
import sys
from pathlib import Path

PAUSA_JUNTA = 0.22
FOLGA_FIM = 0.10
FOLGA_INICIO = 0.04
ZOOM_MAX = 1.12


def ajustar(pieces):
    juntou = 0
    out = []
    for p in pieces:
        q = out[-1] if out else None
        if q and q.get("shot") == p.get("shot") and 0 <= p["s"] - q["e"] <= PAUSA_JUNTA:
            q["e"] = p["e"]
            q["words"] = q["words"] + p["words"]
            q["gain"] = round((q.get("gain", 0) + p.get("gain", 0)) / 2, 1)
            q["alerta_ganho"] = bool(q.get("alerta_ganho") or p.get("alerta_ganho"))
            juntou += 1
        else:
            out.append(dict(p))
    folgas = 0
    for k, p in enumerate(out):
        ant = out[k - 1] if k else None
        prox = out[k + 1] if k + 1 < len(out) else None
        lim_ini = ant["e"] + 0.01 if ant and ant["e"] <= p["s"] else 0.0
        novo_s = max(lim_ini, p["s"] - FOLGA_INICIO)
        ultima = max((w["e"] for w in p["words"]), default=p["e"])
        alvo = max(p["e"], ultima + FOLGA_FIM)
        if prox and prox["s"] >= p["e"]:
            alvo = min(alvo, max(p["e"], prox["s"] - FOLGA_INICIO - 0.01))
        if novo_s < p["s"] - 0.005 or alvo > p["e"] + 0.005:
            folgas += 1
        p["s"], p["e"] = round(novo_s, 3), round(alvo, 3)
    zooms = 0
    for p in out:
        if p.get("zoom", 1) > ZOOM_MAX:
            p["zoom"] = ZOOM_MAX
            zooms += 1
    t = 0.0
    for p in out:
        p["t0"] = round(t, 3)
        t += p["e"] - p["s"]
        p["t1"] = round(t, 3)
    return out, {"pausas_mantidas": juntou, "emendas_com_folga": folgas, "zooms_reduzidos": zooms, "pecas": len(out)}


def cmd_plano(W):
    W = Path(W).resolve()
    arq = W / "plano.json"
    P = json.loads(arq.read_text(encoding="utf-8"))
    if P.get("padrao_time"):
        print("padrão do time já aplicado neste plano")
        return P["padrao_time"]
    (W / "plano.antes_padrao.json").write_text(arq.read_text(encoding="utf-8"), encoding="utf-8")
    P["pieces"], resumo = ajustar(P["pieces"])
    P["padrao_time"] = resumo
    arq.write_text(json.dumps(P, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(W / "linha_do_tempo.txt", "w", encoding="utf-8") as f:
        f.write("# tempo_final | palavras (use estes tempos em cenas.json)\n")
        for p in P["pieces"]:
            f.write("{:7.2f}-{:7.2f} | {}{}\n".format(p["t0"], p["t1"], " ".join(w["w"] for w in p["words"]),
                                                      "   [GANHO ALTO {} dB: confira se é o ledor]".format(p["gain"]) if p.get("alerta_ganho") else ""))
    print("padrão do time: {pausas_mantidas} pausa(s) curta(s) mantida(s), {emendas_com_folga} emenda(s) com folga, "
          "{zooms_reduzidos} zoom(s) reduzido(s) para 1,12x; {pecas} peças".format(**resumo))
    return resumo


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "plano":
        sys.exit(__doc__)
    cmd_plano(sys.argv[2])
