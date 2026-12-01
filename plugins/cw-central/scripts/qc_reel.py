#!/usr/bin/env python3
"""Conferência medida do reel do FabI.Ano (esteira), depois do render e antes da prévia. Mede, não acha:

  duração          acima de CW_REEL_MAX (90 s)                                   grave (Reels acima disso não vão para a aba Reels)
  tela preta       0,5 s ou mais de preto fora da vinheta                         grave
  imagem parada    3 s ou mais sem mudar nada (render que travou num quadro)      aviso
  volume           volume integrado fora de -18 a -10 LUFS                        aviso
  ouvido           confere_reel.py do cw-cortes (retake repetido, sílaba comida, legenda × fala, vinheta, CTA,
                   voz de fundo, palavrão, marca na legenda): BLOCKER e HIGH são graves, MEDIUM é aviso
  plano            pelo cenas-reel.json do Reels-CW-01 (sem ele, não roda):
                   área segura: legenda ou pílula fora da tela é grave; acima de Y_TOPO, abaixo de Y_FUNDO ou na faixa
                   dos botões do Instagram (direita, a partir de Y_BOTOES) é aviso
                   proporção: tela do sistema fora de 15–35% do reel, cartão cheio > 8% do reel, dois cartões cheios
                   seguidos, mais de 2 cartões de número ou número > 6 s, pílulas em menos de 35% do tempo de rosto: aviso

Grave = a prévia chega marcada "DEFEITO NA CONFERÊNCIA" e não é aprovada sozinha. Sem o cw-cortes no servidor, o ouvido
não roda e isso vira aviso (o resto vale igual).

uso: qc_reel.py <final.mp4> --pasta <trabalho> [--bruto <pasta do bruto>] [--json saida.json]
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VIDEO = re.compile(r"\.(mp4|mov|mkv|m4v)$", re.I)
MAX_S = float(os.environ.get("CW_REEL_MAX") or 90)
def so_aviso():   # R8 voz de fundo, R10 fala escondida + as que o time marcou "não é defeito" 3+ vezes (a esteira calibra a cada reel)
    return {x.strip() for x in (os.environ.get("CW_QC_SO_AVISO") or "R8,R10").split(",") if x.strip()}
VINHETA_S = 4.0   # o fim do Reels-CW-01 é a vinheta (3,7 s): preto e imagem parada ali não contam
W, H = 1080, 1920   # coordenadas do plano do motor reelscw
# área segura (px em 1080x1920). O motor já põe a legenda entre 1215 e 1700 e as pílulas a partir de 190: os limites
# deixam o estilo aprovado passar e pegam o que foi parar onde o Instagram cobre (título no topo, legenda do post e
# botões embaixo e à direita). Ajuste aqui se o app mudar.
Y_TOPO = int(os.environ.get("CW_REEL_Y_TOPO") or 150)
Y_FUNDO = int(os.environ.get("CW_REEL_Y_FUNDO") or 1720)
Y_BOTOES, X_BOTOES = 1100, 940   # faixa dos botões (curtir, comentar, enviar) na lateral direita
CHEIOS = ("lista", "numero", "marca")   # cartões que trocam o quadro inteiro (o rosto some)


def _ff(args, timeout=600):
    return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats"] + args, capture_output=True, text=True, timeout=timeout)


def duracao(arq):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(arq)],
                           capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip())
    except (ValueError, subprocess.TimeoutExpired):
        return None


def trechos(stderr, nome):
    """[(início, fim)] dos black_start/black_end ou freeze_start/freeze_end do ffmpeg."""
    ini = [float(x) for x in re.findall(r"{}_start:\s*([\d.]+)".format(nome), stderr)]
    fim = [float(x) for x in re.findall(r"{}_end:\s*([\d.]+)".format(nome), stderr)]
    return [(a, fim[k] if k < len(fim) else None) for k, a in enumerate(ini)]


def medir_imagem(arq, dur):
    graves, avisos = [], []
    try:
        r = _ff(["-i", str(arq), "-an", "-vf", "scale=270:-2,blackdetect=d=0.5:pix_th=0.08,freezedetect=n=0.003:d=3", "-f", "null", "-"])
    except subprocess.TimeoutExpired:
        return [], ["imagem: a medição não terminou"]
    limite = (dur or 0) - VINHETA_S
    for a, b in trechos(r.stderr, "black"):
        if a < limite:
            graves.append("Tela preta de {:.1f} s a {} (fora da vinheta)".format(a, "{:.1f} s".format(b) if b else "o fim"))
    for a, b in trechos(r.stderr, "lavfi.freezedetect.freeze"):
        if a < limite:
            avisos.append("Imagem parada de {:.1f} s a {} (render travou num quadro?)".format(a, "{:.1f} s".format(b) if b else "o fim"))
    return graves, avisos


def vinheta_cw():
    lib = Path(os.environ.get("CW_BIBLIOTECA") or Path(os.environ.get("CW_DRIVE") or Path.home() / "Drive") / "CW Cast - Cortes" / "3. BIBLIOTECA" / "Cardápio Web")
    v = lib / "2. Logos e vinhetas" / "vinheta - finalizacao cw.mp4"
    return v if v.is_file() else None


def _quadro(arq, t):
    """Quadro em cinza 36x64 no segundo t (lista de 2304 valores) ou None."""
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "{:.3f}".format(max(t, 0)), "-i", str(arq), "-frames:v", "1",
                            "-vf", "scale=36:64,format=gray", "-f", "rawvideo", "-"], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    return list(r.stdout) if len(r.stdout) == 36 * 64 else None


def medir_final(arq, dur):
    """(1.87.0) O fim do reel tem de ser só a vinheta da Cardápio Web (Felipe, 01/12/2026: "um take do vídeo apareceu no lugar da
    transição final"). Compara 4 quadros do fim do reel com os mesmos pontos da vinheta; diferença média alta = take no lugar."""
    v = vinheta_cw()
    dv = duracao(v) if v else None
    if not v or not dv or not dur or dur < dv + 1:
        return [], ([] if v else ["final: não achei a vinheta da Cardápio Web na biblioteca para comparar"])
    difs = []
    for frac in (0.15, 0.4, 0.65, 0.9):
        a, b = _quadro(arq, dur - dv + frac * dv), _quadro(v, frac * dv)
        if a and b:
            difs.append(sum(abs(x - y) for x, y in zip(a, b)) / len(a))
    if len(difs) < 3:
        return [], ["final: não consegui ler os quadros do fim para comparar com a vinheta"]
    ruins = [d for d in difs if d > 40]
    if len(ruins) >= 2:
        return ["O fim do reel não é a vinheta da Cardápio Web (diferença média {:.0f} nos últimos {:.1f} s): deixe no final só a "
                "transição da marca, sem take do vídeo".format(sum(difs) / len(difs), dv)], []
    return [], []


def medir_volume(arq):
    try:
        r = _ff(["-i", str(arq), "-vn", "-af", "ebur128", "-f", "null", "-"])
    except subprocess.TimeoutExpired:
        return []
    m = re.findall(r"I:\s*(-?[\d.]+)\s*LUFS", r.stderr)
    if not m:
        return []
    lufs = float(m[-1])
    if lufs < -18 or lufs > -10:
        return ["Volume do reel em {:.1f} LUFS (o padrão é perto de -14): {}".format(lufs, "baixo" if lufs < -18 else "alto demais, pode distorcer")]
    return []


def confere_reel():
    """O confere_reel.py do cw-cortes instalado no servidor (o mesmo caminho que a esteira usa para o timeu01)."""
    home = Path.home()
    achados = sorted(home.glob(".claude/plugins/marketplaces/*/plugins/cw-cortes/skills/revisor-cortes/confere_reel.py"))
    local = Path(__file__).resolve().parents[2] / "cw-cortes" / "skills" / "revisor-cortes" / "confere_reel.py"   # no repositório
    return achados[-1] if achados else (local if local.exists() else None)


def _t(x, chave):
    try:
        return float(x.get(chave))
    except (TypeError, ValueError, AttributeError):
        return None


def _uniao(trechos):
    tot, fim = 0.0, None
    for a, b in sorted(trechos):
        if fim is None or a > fim:
            tot += b - a
            fim = b
        elif b > fim:
            tot += b - fim
            fim = b
    return tot


def medir_plano(cenas_arq, dur):
    """Área segura e proporção pelo plano do Reels-CW-01. Devolve (graves, avisos, resumo)."""
    try:
        pl = json.loads(Path(cenas_arq).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ["plano do reel ilegível: área segura e proporção não conferidas"], {}
    graves, avisos = [], []
    fala = max(1.0, (dur or 0) - (VINHETA_S if pl.get("vinheta") else 0))
    cenas = [c for c in pl.get("cenas") or [] if isinstance(c, dict) and _t(c, "t0") is not None and _t(c, "t1") is not None]
    camadas = [c for c in pl.get("camadas") or [] if isinstance(c, dict) and _t(c, "t0") is not None and _t(c, "t1") is not None]
    # área segura
    yc = _t(pl, "y_chips")
    if yc is not None:
        if yc < 0 or yc > H:
            graves.append("Pílulas fora da tela (y_chips {:.0f})".format(yc))
        elif yc < Y_TOPO:
            avisos.append("Pílulas em y {:.0f}: o título do Instagram cobre acima de {}".format(yc, Y_TOPO))
    for c in cenas + camadas:
        for chave in ("y_legenda", "y"):
            y = _t(c, chave)
            if y is None:
                continue
            onde = "{} {} ({:.1f}–{:.1f} s)".format(c.get("tipo"), "legenda" if chave == "y_legenda" else "posição", _t(c, "t0"), _t(c, "t1"))
            if y < 0 or y > H:
                graves.append("{} fora da tela (y {:.0f})".format(onde, y))
            elif y > Y_FUNDO:
                avisos.append("{} em y {:.0f}: a legenda do post cobre abaixo de {}".format(onde, y, Y_FUNDO))
            elif y < Y_TOPO:
                avisos.append("{} em y {:.0f}: o título do Instagram cobre acima de {}".format(onde, y, Y_TOPO))
        x = _t(c, "x")
        if x is not None and x > X_BOTOES and (_t(c, "y") or 0) > Y_BOTOES:
            avisos.append("{} em x {:.0f}, y {:.0f}: os botões do Instagram cobrem".format(c.get("tipo"), x, _t(c, "y")))
    # proporção
    tela = _uniao([(_t(c, "t0"), _t(c, "t1")) for c in cenas if c.get("tipo") == "tela"])
    if tela and not 0.15 <= tela / fala <= 0.35:
        avisos.append("Tela do sistema em {:.0f}% do reel (o estilo pede 20–30%)".format(100 * tela / fala))
    cheios = sorted([c for c in cenas if c.get("tipo") in CHEIOS], key=lambda c: _t(c, "t0"))
    for c in cheios:
        d = _t(c, "t1") - _t(c, "t0")
        if c.get("tipo") != "marca" and d > 0.08 * fala and not (c.get("tipo") == "numero" and d <= 6):
            avisos.append("Cartão {} com {:.1f} s ({:.0f}% do reel; o máximo é 8%)".format(c.get("tipo"), d, 100 * d / fala))
    for a, b in zip(cheios, cheios[1:]):
        if _t(b, "t0") - _t(a, "t1") < 0.5 and not (a.get("tipo") == "marca" or b.get("tipo") == "marca"):
            avisos.append("Dois cartões cheios seguidos ({} e {}, em {:.1f} s): o rosto precisa aparecer entre eles".format(a.get("tipo"), b.get("tipo"), _t(b, "t0")))
    nums = [c for c in cheios if c.get("tipo") == "numero"]
    if len(nums) > 2:
        avisos.append("{} cartões de número (o máximo é 2)".format(len(nums)))
    for c in nums:
        if _t(c, "t1") - _t(c, "t0") > 6:
            avisos.append("Cartão de número com {:.1f} s (o máximo é 6 s)".format(_t(c, "t1") - _t(c, "t0")))
    chips = _uniao([(_t(c, "t0"), _t(c, "t1")) for c in camadas])
    rosto = fala - _uniao([(_t(c, "t0"), _t(c, "t1")) for c in cenas])
    if rosto > 5 and chips / rosto < 0.35:   # o estilo pede ~60%; os exemplos aprovados ficam perto de 44%
        avisos.append("Pílulas em {:.0f}% do tempo de rosto (o estilo pede ~60%)".format(100 * chips / rosto))
    return graves, avisos, {"tela_pct": round(100 * tela / fala, 1), "cheios": len(cheios), "numeros": len(nums),
                            "pilulas_pct": round(100 * chips / rosto, 1) if rosto > 0 else None}


def mais_novo(pasta, padrao):
    arqs = [p for p in Path(pasta).rglob(padrao) if p.is_file()]
    return max(arqs, key=lambda p: p.stat().st_mtime) if arqs else None


def ouvir(final, pasta, bruto, cenas=True, so=None, nome="qc_reel_ouvido.json"):
    """confere_reel no vídeo. cenas=False: sem plano (montagem); so: só esses itens (ex.: R1, R2, R8, R10 na montagem)."""
    script = confere_reel()
    if not script:
        return [], ["conferência de ouvido não rodou: o cw-cortes não está instalado neste servidor"], []
    saida = Path(pasta) / nome
    saida.unlink(missing_ok=True)
    cmd = [sys.executable, str(script), str(final), "--json", str(saida), "--cache-dir", str(Path(pasta) / ".qc_reel")]
    plano = mais_novo(pasta, "cenas-reel*.json") if cenas else None
    if plano:
        cmd += ["--cenas", str(plano)]
    clip = mais_novo(pasta, "clip-reel*.mp4") if cenas else None
    if clip:
        cmd += ["--clip", str(clip)]
    b = bruto_principal(bruto)
    if b:
        cmd += ["--bruto", str(b)]
    try:   # sem -I: a transcrição do confere_reel vai para a Groq pelo faster_whisper da esteira (PYTHONPATH)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1500, cwd=str(pasta))
    except subprocess.TimeoutExpired:
        return [], ["conferência de ouvido passou de 25 min e foi parada"], []
    try:
        res = json.loads(saida.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ["conferência de ouvido não rodou: " + ((r.stderr or r.stdout).strip().splitlines() or ["sem saída"])[-1][:200]], []
    graves, avisos, so_av = [], [], so_aviso()
    achados = [x for x in res.get("achados") or [] if not so or x.get("item") in so]
    for x in achados:   # "texto" é o que o confere_reel compara para liberar um alarme falso (a 1ª frase entre aspas)
        q = re.findall(r'"([^"]+)"', re.sub(r"^LIBERADO \([^)]*\): ", "", x.get("obs") or ""))
        x["texto"] = q[0] if q else (x.get("obs") or "")
        x["liberado"] = (x.get("obs") or "").startswith("LIBERADO")
        txt = "{} {:.1f} s: {} [{}]".format(x.get("item"), float(x.get("t") or 0), x.get("obs") or "", x.get("etapa") or "")
        if x.get("sev") in ("BLOCKER", "HIGH") and x.get("item") not in so_av:
            graves.append(txt)
        elif x.get("sev") in ("BLOCKER", "HIGH"):   # alarme que erra muito em vídeo de rua e em trecho acelerado: aviso, não correção
            avisos.append("(confira) " + txt)
        elif x.get("sev") == "MEDIUM":
            avisos.append(txt)
    return graves, avisos, achados


def bruto_principal(bruto):
    if not bruto or not Path(bruto).exists():
        return None
    videos = [p for p in Path(bruto).rglob("*") if p.is_file() and VIDEO.search(p.name)] if Path(bruto).is_dir() else [Path(bruto)]
    return max(videos, key=lambda p: p.stat().st_size) if videos else None


def conferir_montagem(montagem, pasta, bruto=None):
    """Portão da montagem (antes do plano visual): só o que nasce na limpeza e nas emendas."""
    graves, avisos, achados = ouvir(montagem, pasta, bruto, cenas=False, so={"R1", "R2", "R8", "R10"}, nome="qc_montagem_ouvido.json")
    return {"graves": graves, "avisos": avisos, "ouvido": achados}


def conferir(final, pasta, bruto=None):
    dur = duracao(final)
    graves, avisos = [], []
    if dur is None:
        return {"graves": ["Não consegui ler o vídeo final (arquivo estragado?)"], "avisos": [], "duracao": None}
    if dur > MAX_S:
        graves.append("Reel com {:.0f} s: passa de {:.0f} s (o Instagram não mostra na aba Reels de quem não segue)".format(dur, MAX_S))
    g, a = medir_imagem(final, dur)
    graves += g
    avisos += a + medir_volume(final)
    g, a = medir_final(final, dur)
    graves += g
    avisos += a
    g, a, achados = ouvir(final, pasta, bruto)
    graves += g
    avisos += a
    plano, resumo = mais_novo(pasta, "cenas-reel*.json"), {}
    if plano:
        g, a, resumo = medir_plano(plano, dur)
        graves += g
        avisos += a
    b = bruto_principal(bruto)
    return {"graves": graves, "avisos": avisos, "duracao": round(dur, 2), "ouvido": achados, "plano": resumo,
            "bruto": b.name if b else None, "bruto_tam": b.stat().st_size if b else None}


# ───────────────────────────── pedido item por item (o que a pessoa pediu foi feito? com prova, não com "acho que sim")
ITENS = [   # (tipo, regex do pedido); a ordem importa: o primeiro que casar decide
    ("menos_zoom", r"(menos|tira\w*|sem|excesso de|exagero de)\s+(o\s+)?zoom|zoom (demais|exagerado)|muito zoom"),
    ("desacelerar", r"c[aâ]mera lenta|desaceler|slow|mais devagar"),
    ("acelerar", r"aceler|mais r[aá]pido|speed|\b[2-4]\s?x\b"),
    ("congelar", r"congel|freeze|parar a imagem"),
    ("transicao", r"transi[cç]|whip|flash"),
    ("cortar_menos", r"cort(ou|a|ando|ar)\s+(de)?mais|perde\w*\s+conte[uú]do|cortar menos|corta menos|mant(er|enha)\s+(a\s+)?fala|n[aã]o cort"),
    ("encerramento", r"encerramento|finaliza[cç]|vinheta|final (da marca|padr)|logo no final|fechamento"),
    ("musica", r"m[uú]sica|trilha|som de fundo|fundo musical"),
    ("zoom", r"zoom|aproxim|punch"),
    ("legenda", r"legenda"),
]


def _dialogos(ass):
    """[(início, fim)] das falas legendadas (legenda.ass)."""
    out = []
    try:
        for ln in Path(ass).read_text(encoding="utf-8").splitlines():
            m = re.match(r"Dialogue:\s*\d+,(\d+):(\d+):([\d.]+),(\d+):(\d+):([\d.]+),", ln)
            if m:
                h1, m1, s1, h2, m2, s2 = m.groups()
                out.append((int(h1) * 3600 + int(m1) * 60 + float(s1), int(h2) * 3600 + int(m2) * 60 + float(s2)))
    except OSError:
        pass
    return sorted(out)


def trilha_nos_silencios(final, ass, total):
    """volume (LUFS momentâneo, mediana) da trilha nos trechos SEM fala do vídeo (fora das legendas, 0,8 s ou mais).
    None = não deu para medir (sem trechos sem fala)."""
    falas = _dialogos(ass)
    vazios, cur = [], 0.0
    for a, b in falas:
        if a - cur >= 0.8:
            vazios.append((cur + 0.2, a - 0.2))
        cur = max(cur, b)
    if total - cur >= 0.8:
        vazios.append((cur + 0.2, total - 0.2))
    vazios = [(a, b) for a, b in vazios if b - a >= 0.4][:12]
    if not vazios:
        return None
    vals = []
    for a, b in vazios:
        try:
            r = _ff(["-ss", "{:.2f}".format(a), "-t", "{:.2f}".format(b - a), "-i", str(final), "-vn", "-af", "ebur128", "-f", "null", "-"], timeout=120)
        except subprocess.TimeoutExpired:
            continue
        m = re.findall(r"I:\s*(-?[\d.]+)\s*LUFS", r.stderr)
        if m and float(m[-1]) > -70:
            vals.append(float(m[-1]))
    return round(sorted(vals)[len(vals) // 2], 1) if vals else -70.0


def conferir_pedido(itens, pasta, final):
    """itens = textos do pedido (ajuste ou briefing). Devolve [{item, tipo, status: feito|nao_feito|sem_medida, prova}].
    Mede contra edicao_aplicada.json, montagem.json, checagem_frases.json, legenda.ass e o próprio vídeo."""
    pasta = Path(pasta)
    ler = lambda n: json.loads((pasta / n).read_text(encoding="utf-8")) if (pasta / n).exists() else {}
    ap, mont, chk = ler("edicao_aplicada.json"), ler("montagem.json"), ler("checagem_frases.json")
    total = float(ap.get("total") or mont.get("total") or 0)
    dur = duracao(final) or 0
    out = []
    for txt in itens:
        t = (txt or "").strip()
        if not t:
            continue
        tipo = next((k for k, rx in ITENS if re.search(rx, t, re.I)), None)
        st, prova = "sem_medida", "não dá para medir este pedido; conferir no vídeo"
        if tipo == "acelerar":
            vs = [v for v in ap.get("velocidade") or [] if v.get("fator", 1) > 1.05]
            st = "feito" if vs else "nao_feito"
            prova = ("; ".join("{:.1f}–{:.1f}s a {:.3g}x".format(v["t0"], v["t1"], v["fator"]) for v in vs[:4]) if vs else "nenhum trecho acelerado no vídeo")
        elif tipo == "desacelerar":
            vs = [v for v in ap.get("velocidade") or [] if v.get("fator", 1) < 0.95]
            st = "feito" if vs else "nao_feito"
            prova = ("; ".join("{:.1f}–{:.1f}s a {:.3g}x".format(v["t0"], v["t1"], v["fator"]) for v in vs[:4]) if vs else "nenhum trecho em câmera lenta")
        elif tipo == "congelar":
            cs = ap.get("congelar") or []
            st = "feito" if cs else "nao_feito"
            prova = ", ".join("{:.1f}s".format(c["t0"]) for c in cs) if cs else "nenhum quadro congelado"
        elif tipo == "transicao":
            ts = ap.get("transicoes") or []
            st = "feito" if ts else "nao_feito"
            prova = ", ".join("{} em {:.1f}s".format(x.get("estilo"), x["em"]) for x in ts) if ts else "nenhuma transição no plano de edição"
        elif tipo == "menos_zoom":
            zm = ap.get("zoom_max")
            pun = [z for z in ap.get("zoom") or [] if float(z.get("escala", 1)) > 1.12]
            st = "feito" if (zm is not None and float(zm) <= 1.12 and not pun) else "nao_feito"
            prova = "teto de zoom {}{}".format(zm if zm is not None else "não definido", ", com punch acima de 1,12" if pun else "")
        elif tipo == "zoom":
            zs = ap.get("zoom") or []
            st = "feito" if zs else "nao_feito"
            prova = ", ".join("{} {:.1f}–{:.1f}s".format(z.get("modo"), z["de"], z["ate"]) for z in zs[:4]) if zs else "nenhum zoom no plano de edição"
        elif tipo == "cortar_menos":
            r = (chk.get("resumo") or {})
            if r:
                st = "feito" if (r.get("sumiram", 1) == 0 and r.get("meta_80pct")) else "nao_feito"
                prova = "{} frase(s) sumiram; o reel tem {:.0f}% da fala útil do bruto".format(r.get("sumiram"), 100 * (r.get("proporcao_duracao") or 0))
        elif tipo == "encerramento":
            st = "feito" if (total and dur - total >= 2.0) else "nao_feito"
            prova = "{:.1f}s de encerramento depois do conteúdo".format(max(dur - total, 0)) if total else "sem a duração do conteúdo"
        elif tipo == "musica":
            m = ap.get("musica") or {}
            nivel = trilha_nos_silencios(final, pasta / "legenda.ass", total or dur)
            if nivel is None:
                st, prova = ("feito" if m.get("lufs", -99) >= -32 else "nao_feito"), "trilha a {} LUFS (sem trechos sem fala para ouvir)".format(m.get("lufs"))
            else:
                st = "feito" if nivel >= -36 else "nao_feito"
                prova = "trilha a {:.0f} LUFS nos trechos sem fala (audível a partir de −36)".format(nivel)
        elif tipo == "legenda":
            n = len(_dialogos(pasta / "legenda.ass"))
            st, prova = ("feito", "{} legendas no vídeo (o texto confira na prévia)".format(n)) if n else ("nao_feito", "sem legenda no vídeo")
        out.append({"item": t[:200], "tipo": tipo or "outro", "status": st, "prova": prova})
    return out


def resumo_pedido(lista):
    """texto curto ✅/❌/❓ para a prévia e o WhatsApp."""
    ic = {"feito": "✅", "nao_feito": "❌", "sem_medida": "❓"}
    return "\n".join("{} {} — {}".format(ic[x["status"]], x["item"], x["prova"]) for x in lista)


def main():
    ap = argparse.ArgumentParser(description="Conferência medida do reel (esteira)")
    ap.add_argument("final")
    ap.add_argument("--pasta", required=True)
    ap.add_argument("--bruto")
    ap.add_argument("--json")
    a = ap.parse_args()
    res = conferir(Path(a.final), Path(a.pasta), a.bruto)
    if a.json:
        Path(a.json).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for x in res["graves"]:
        print("GRAVE ", x)
    for x in res["avisos"]:
        print("aviso ", x)
    print("ok" if not res["graves"] else "{} grave(s)".format(len(res["graves"])))


if __name__ == "__main__":
    main()
