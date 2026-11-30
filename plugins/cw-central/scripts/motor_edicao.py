#!/usr/bin/env python3
"""Motor de edição comum dos estilos (começa pelo FabI.Ano). Só ffmpeg + numpy.

O estilo monta as peças do bruto (s, e = trecho do bruto; t0, t1 = tempo no vídeo); este módulo aplica o PLANO DE EDIÇÃO
(edicao.json na pasta de trabalho), que diz o que um editor faria além do corte:

  {"velocidade": [{"bruto_de": 40.2, "bruto_ate": 48.0, "fator": 2.5}],      # acelera (>1) ou desacelera (<1) o trecho do BRUTO;
                                                                              # trecho que o plano tinha cortado volta acelerado e mudo
   "congelar":   [{"em": 12.4, "dur": 0.8}],                                  # congela o quadro (tempo da linha_do_tempo)
   "zoom":       [{"de": 3.1, "ate": 3.6, "escala": 1.12, "modo": "punch"},   # punch-in rápido e volta
                  {"de": 20, "ate": 26, "escala": 1.06, "modo": "lento"}],     # aproximação lenta
   "zoom_max":   1.15,                                                       # teto do zoom de enquadramento (pedido "menos zoom")
   "transicoes": [{"em": 18.0, "estilo": "flash"}],                           # flash (cor da marca) | blur | whip (blur + deslize), com whoosh
   "musica":     {"arquivo": "assets/trilhas/x.m4a", "nivel": "medio", "ducking": true,
                  "entra": 0, "sai": null, "pausas": [[30.0, 31.5]]},          # nivel: baixo | medio | alto | <LUFS>; pausas = silêncio dramático
   "no_beat":    true}                                                        # puxa punch/flash/whoosh para o beat da trilha (até 0,15 s)

Tempos de congelar/zoom/transicoes/musica = tempos da linha_do_tempo.txt (o corte SEM velocidade, como as cenas).
O motor devolve tudo nos tempos do vídeo final e grava edicao_aplicada.json (a conferência mede contra ele).
"""
import json
import math
import subprocess
from pathlib import Path

import numpy as np

NIVEL_MUSICA = {"baixo": -30.0, "medio": -24.0, "alto": -20.0}   # LUFS da trilha antes do ducking (a voz fica em ~-14)
LIMITE_FATOR = (0.25, 8.0)
FALA_ACELERADA_MAX = 1.25   # acima disso a fala vira "esquilo": trecho com fala não acelera mais que isso


def ler_plano(W):
    p = Path(W) / "edicao.json"
    if not p.exists():
        return {}
    try:
        plano = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SystemExit("edicao.json ilegível: {}".format(e))
    return plano if isinstance(plano, dict) else {}


# ───────────────────────────── linha do tempo com velocidade
def _corta_peca(p, a, b):
    """parte da peça p entre os tempos do BRUTO a..b (palavras que caem dentro vão junto)."""
    q = dict(p)
    q["s"], q["e"] = round(max(p["s"], a), 3), round(min(p["e"], b), 3)
    q["words"] = [w for w in p.get("words", []) if q["s"] - 0.01 <= (w["s"] + w["e"]) / 2 <= q["e"] + 0.01]
    return q


def _partes_fala(p, a, b, palavras=None, folga=0.12, pausa=0.4):
    """divide a..b (bruto) em blocos de fala e de silêncio (pausa ≥ 0,4 s entre palavras), para acelerar só o silêncio de verdade.
    A fala vem da transcrição INTEIRA do bruto (palavras), não das palavras da peça: a peça pode ter perdido as palavras."""
    fonte = palavras if palavras is not None else p.get("words", [])
    ws = sorted((w for w in fonte if w["e"] > a and w["s"] < b), key=lambda w: w["s"])
    blocos, cur = [], None
    for w in ws:
        s0, e0 = max(a, w["s"] - folga), min(b, w["e"] + folga)
        if cur and s0 - cur[1] < pausa:
            cur[1] = max(cur[1], e0)
        else:
            if cur:
                blocos.append(cur)
            cur = [s0, e0]
    if cur:
        blocos.append(cur)
    cortes, t = [], a
    for s0, e0 in blocos:
        if s0 - t >= 0.04:
            cortes.append((t, s0))
        cortes.append((max(s0, t), e0))
        t = e0
    if b - t >= 0.04:
        cortes.append((t, b))
    out = []
    for x, y in cortes:
        if y - x < 0.04:
            continue
        q = _corta_peca(p, x, y)
        q["_fala"] = any(w["e"] > x + 0.02 and w["s"] < y - 0.02 for w in ws)
        out.append(q)
    return out


def aplicar_velocidade(pieces, regras, avisos, palavras=None):
    """pieces (ordem do vídeo, com s/e do bruto) + regras de velocidade → peças novas com "vel" (e "mudo" nas que voltaram).
    Recalcula t0/t1. Fala acelerada além de FALA_ACELERADA_MAX é limitada (vira aviso)."""
    regras = sorted([dict(r) for r in regras or [] if r.get("bruto_ate", 0) > r.get("bruto_de", 0)], key=lambda r: r["bruto_de"])
    out = [dict(p, vel=float(p.get("vel", 1.0))) for p in pieces]
    for r in regras:
        f = min(max(float(r.get("fator", 1.0)), LIMITE_FATOR[0]), LIMITE_FATOR[1])
        a, b = float(r["bruto_de"]), float(r["bruto_ate"])
        novas = []
        for p in out:
            if p["e"] <= a or p["s"] >= b:
                novas.append(p)
                continue
            for x, y, dentro in ((p["s"], a, False), (max(p["s"], a), min(p["e"], b), True), (b, p["e"], False)):
                if y - x < 0.04:
                    continue
                if not dentro:
                    novas.append(_corta_peca(p, x, y))
                    continue
                for q in _partes_fala(p, x, y, palavras):   # dentro: o silêncio acelera no fator pedido; a fala, no máximo FALA_ACELERADA_MAX
                    fv = f
                    if q.pop("_fala") and f > FALA_ACELERADA_MAX:
                        fv = FALA_ACELERADA_MAX
                        avisos.append("fala em {:.1f}-{:.1f}s do bruto acelerada só {:.2f}x (pedido {:.1f}x) para a voz não distorcer"
                                      .format(q["s"], q["e"], fv, f))
                    q["vel"] = fv
                    novas.append(q)
        out = novas
        # trecho do bruto que NÃO está em nenhuma peça (o plano cortou): volta acelerado e mudo, na ordem do bruto
        cobertos = sorted((p["s"], p["e"]) for p in out if p["e"] > a and p["s"] < b)
        buracos, cur = [], a
        for x, y in cobertos:
            if x - cur > 0.3:
                buracos.append((cur, x))
            cur = max(cur, y)
        if b - cur > 0.3:
            buracos.append((cur, b))
        for x, y in buracos:
            viz = min(out, key=lambda p: min(abs(p["s"] - y), abs(p["e"] - x))) if out else {}
            nova = {"s": round(x, 3), "e": round(y, 3), "words": [], "vel": f, "mudo": True, "gain": 0.0, "alerta_ganho": False,
                    "fx": viz.get("fx", 0.5), "fy": viz.get("fy", 0.4), "shot": viz.get("shot", 0), "inserida": True}
            pos = next((i for i, p in enumerate(out) if p["s"] >= y), len(out))
            out.insert(pos, nova)
    t = 0.0
    for p in out:
        p["t0"] = round(t, 3)
        t += (p["e"] - p["s"]) / p["vel"]
        p["t1"] = round(t, 3)
    return out


def aplicar_congelar(pieces, regras, mapa):
    """insere quadros congelados (peça de 1 quadro esticada) logo depois do tempo pedido (tempo da linha_do_tempo)."""
    for r in sorted(regras or [], key=lambda r: -float(r.get("em", 0))):
        em, d = float(r.get("em", 0)), min(max(float(r.get("dur", 0.8)), 0.2), 3.0)
        b = mapa.para_bruto(em)
        if b is None:
            continue
        i = next((k for k, p in enumerate(pieces) if p["s"] - 1e-3 <= b <= p["e"] + 1e-3), None)
        if i is None:
            continue
        p = pieces[i]
        antes, depois = _corta_peca(p, p["s"], b), _corta_peca(p, b, p["e"])
        gelo = {"s": round(b, 3), "e": round(b + 0.034, 3), "words": [], "vel": 1.0, "mudo": True, "congelar": d, "gain": 0.0,
                "alerta_ganho": False, "fx": p.get("fx", 0.5), "fy": p.get("fy", 0.4), "shot": p.get("shot", 0), "inserida": True}
        antes["vel"] = depois["vel"] = p.get("vel", 1.0)
        pieces[i:i + 1] = [x for x in (antes, gelo, depois) if x is gelo or x["e"] - x["s"] >= 0.04]
    t = 0.0
    for p in pieces:
        p["t0"] = round(t, 3)
        t += p["congelar"] if p.get("congelar") else (p["e"] - p["s"]) / p.get("vel", 1.0)
        p["t1"] = round(t, 3)
    return pieces


class Mapa:
    """tempo da linha_do_tempo (corte sem velocidade) → bruto → tempo do vídeo final (com velocidade e congelados)."""
    def __init__(self, antigas, novas=None):
        self.antigas, self.novas = antigas, novas or antigas

    def para_bruto(self, t):
        for p in self.antigas:
            if p["t0"] - 1e-3 <= t <= p["t1"] + 1e-3:
                return p["s"] + (t - p["t0"]) * p.get("vel", 1.0)
        return None

    def para_final(self, t):
        b = self.para_bruto(t)
        if b is None:
            return min(max(t, 0.0), self.novas[-1]["t1"]) if self.novas else t
        for p in self.novas:
            if p.get("congelar"):
                continue
            if p["s"] - 1e-3 <= b <= p["e"] + 1e-3:
                return round(p["t0"] + (b - p["s"]) / p.get("vel", 1.0), 3)
        depois = [p for p in self.novas if p["s"] > b]
        return depois[0]["t0"] if depois else self.novas[-1]["t1"]


# ───────────────────────────── filtros ffmpeg por peça
def _atempo(f):
    """cadeia de atempo (cada um entre 0,5 e 2) para o fator f."""
    partes = []
    while f > 2.0:
        partes.append(2.0); f /= 2.0
    while f < 0.5:
        partes.append(0.5); f /= 0.5
    partes.append(f)
    return ",".join("atempo={:.4f}".format(x) for x in partes)


def filtro_video_peca(p):
    """trecho de vídeo da peça (antes do crop): trim + velocidade/congelado."""
    if p.get("congelar"):
        return "trim=start={s}:duration=0.034,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={d:.3f}".format(s=p["s"], d=p["congelar"])
    v = p.get("vel", 1.0)
    base = "trim=start={}:end={},setpts=(PTS-STARTPTS)/{:.4f}".format(p["s"], p["e"], v)
    if v < 0.8:   # câmera lenta: mistura quadros para não ficar "travando"
        base += ",minterpolate=fps=30000/1001:mi_mode=blend"
    return base


def filtro_audio_peca(p, sr=48000):
    """áudio da peça: mudo (trecho que voltou acelerado ou congelado) vira silêncio do tamanho certo; fala com velocidade usa atempo."""
    d = p["t1"] - p["t0"]
    if p.get("mudo"):
        return "anullsrc=r={}:cl=mono,atrim=0:{:.3f}".format(sr, d), True
    v = p.get("vel", 1.0)
    f = "atrim=start={}:end={},asetpts=PTS-STARTPTS,volume={}dB,aresample={}".format(p["s"], p["e"], p.get("gain", 0), sr)
    if abs(v - 1.0) > 1e-3:
        f += "," + _atempo(v)
    return f + ",afade=t=in:d=0.006,afade=t=out:st={:.3f}:d=0.006".format(max(d - 0.006, 0)), False


# ───────────────────────────── zoom, transições
def _ease(x):
    return "(1-pow(1-min(max({},0),1),3))".format(x)


def expr_zoom(efeitos):
    """expressão de escala em função de t (1 = sem zoom) para punch-ins e aproximações lentas."""
    termos = []
    for z in efeitos or []:
        a, b, e = float(z["de"]), float(z["ate"]), float(z.get("escala", 1.1)) - 1.0
        if e <= 0 or b <= a:
            continue
        if z.get("modo", "punch") == "lento":
            termos.append("{e:.4f}*min(max((t-{a:.3f})/{d:.3f},0),1)*lt(t,{b:.3f})".format(e=e, a=a, b=b, d=b - a))
        else:   # punch: sobe em 0,15 s, segura, desce em 0,4 s
            termos.append("{e:.4f}*if(lt(t,{a:.3f}),0,if(lt(t,{a2:.3f}),{up},if(lt(t,{b:.3f}),1,max(1-(t-{b:.3f})/0.4,0))))".format(
                e=e, a=a, a2=a + 0.15, b=b, up=_ease("(t-{:.3f})/0.15".format(a))))
    return "1+" + "+".join(termos) if termos else None


def filtro_zoom(efeitos, ow, oh):
    z = expr_zoom(efeitos)
    if not z:
        return None
    return ("scale=w='trunc(iw*({z})/2)*2':h='trunc(ih*({z})/2)*2':eval=frame:flags=bicubic,"
            "crop={ow}:{oh}:'(iw-{ow})/2':'(ih-{oh})/2'").format(z=z, ow=ow, oh=oh)


def filtro_transicoes(transicoes, cor="FFB600"):
    """flash (3 quadros de cor da marca) e blur/whip (desfoque curto na emenda), como filtros encadeados no vídeo final."""
    fs = []
    for tr in transicoes or []:
        t, est = float(tr["em"]), tr.get("estilo", "flash")
        if est == "flash":
            fs.append("drawbox=x=0:y=0:w=iw:h=ih:color=0x{}@0.85:t=fill:enable='between(t,{:.3f},{:.3f})'".format(cor, t - 0.05, t + 0.05))
        else:   # blur / whip: desfoque forte por 0,2 s em volta da emenda
            fs.append("gblur=sigma=28:steps=2:enable='between(t,{:.3f},{:.3f})'".format(t - 0.1, t + 0.1))
            if est == "whip":
                fs.append("gblur=sigma=40:steps=1:enable='between(t,{:.3f},{:.3f})'".format(t - 0.04, t + 0.04))
    return ",".join(fs) or None


# ───────────────────────────── trilha: nível, ducking, pausas, beat
def nivel_lufs(nivel):
    if isinstance(nivel, (int, float)):
        return float(min(max(nivel, -40), -14))
    return NIVEL_MUSICA.get(str(nivel or "medio"), NIVEL_MUSICA["medio"])


def filtro_musica(mi, total, cfg, mapa, voz="voz", saida="mus"):
    """trilha: atrim + loudnorm no nível pedido + fades + pausas (silêncio dramático) + ducking pela voz (sidechain).
    Usa o rótulo [voz] como chave do ducking e devolve (filtro, rótulo da voz que segue para a mistura)."""
    lufs = nivel_lufs(cfg.get("nivel"))
    entra = mapa.para_final(float(cfg.get("entra") or 0)) if cfg.get("entra") else 0.0
    sai = mapa.para_final(float(cfg["sai"])) if cfg.get("sai") else total
    f = ["[{mi}:a]atrim=0:{d:.2f},asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,loudnorm=I={l:.1f}:TP=-6:LRA=11".format(
        mi=mi, d=max(sai - entra, 0.5) + 0.2, l=lufs)]
    f.append("afade=t=in:d=0.6,afade=t=out:st={:.2f}:d=1.2".format(max(sai - entra - 1.2, 0)))
    if entra > 0:
        f.append("adelay={}:all=1".format(int(entra * 1000)))
    for a, b in cfg.get("pausas") or []:
        a, b = mapa.para_final(float(a)), mapa.para_final(float(b))
        f.append("volume=enable='between(t,{:.3f},{:.3f})':volume=0".format(a, b))
    filtro = ",".join(f)
    if cfg.get("ducking", True):
        filtro += "[mus0];[{v}]asplit=2[{v}m][{v}k];[mus0][{v}k]sidechaincompress=threshold=0.03:ratio=8:attack=15:release=350:makeup=1[{s}]".format(v=voz, s=saida)
        return filtro, voz + "m"
    return filtro + "[{}]".format(saida), voz


def beats(arquivo, max_s=600):
    """tempos de beat da trilha (s): fluxo de energia em 10 ms, BPM pela autocorrelação, picos alinhados à grade. Sem libs extras."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-t", str(max_s), "-i", str(arquivo), "-vn", "-ac", "1", "-ar", "11025", "-f", "f32le", "-"],
                         capture_output=True).stdout
    a = np.frombuffer(raw, np.float32)
    if len(a) < 11025 * 4:
        return []
    hop = 110   # ~10 ms
    k = len(a) // hop
    en = np.sqrt((a[:k * hop].reshape(k, hop) ** 2).mean(1))
    on = np.maximum(np.diff(np.log1p(en * 100), prepend=0), 0)
    on = on - np.convolve(on, np.ones(20) / 20, "same")
    on = np.maximum(on, 0)
    lags = np.arange(int(60 / 180 / 0.01), int(60 / 70 / 0.01) + 1)   # 70–180 BPM
    ac = np.array([np.dot(on[:-l], on[l:]) for l in lags])
    if not ac.size or ac.max() <= 0:
        return []
    per = int(lags[int(np.argmax(ac))])
    fase = int(np.argmax([on[f::per].sum() for f in range(per)]))
    return [round((fase + i * per) * 0.01, 3) for i in range(int((k - fase) / per) + 1)]


def no_beat(t, grade, folga=0.15):
    if not grade:
        return t
    b = min(grade, key=lambda x: abs(x - t))
    return b if abs(b - t) <= folga else t


def resolver_efeitos(plano, mapa, entra_musica=0.0, grade=None):
    """zoom/transicoes/congelar do plano nos tempos do vídeo final (e no beat, se pedido)."""
    snap = (lambda t: no_beat(t, [entra_musica + b for b in grade])) if (plano.get("no_beat") and grade) else (lambda t: t)
    zs = []
    for z in plano.get("zoom") or []:
        try:
            a = mapa.para_final(float(z["de"])); b = mapa.para_final(float(z.get("ate", float(z["de"]) + 0.5)))
        except (KeyError, TypeError, ValueError):
            continue
        a2 = snap(a) if z.get("modo", "punch") == "punch" else a
        zs.append(dict(z, de=round(a2, 3), ate=round(max(b + (a2 - a), a2 + 0.2), 3)))
    trs = []
    for tr in plano.get("transicoes") or []:
        try:
            trs.append(dict(tr, em=round(snap(mapa.para_final(float(tr["em"]))), 3)))
        except (KeyError, TypeError, ValueError):
            continue
    return zs, trs
