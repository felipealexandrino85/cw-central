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
    graves, avisos = [], []
    achados = [x for x in res.get("achados") or [] if not so or x.get("item") in so]
    for x in achados:   # "texto" é o que o confere_reel compara para liberar um alarme falso (a 1ª frase entre aspas)
        q = re.findall(r'"([^"]+)"', re.sub(r"^LIBERADO \([^)]*\): ", "", x.get("obs") or ""))
        x["texto"] = q[0] if q else (x.get("obs") or "")
        x["liberado"] = (x.get("obs") or "").startswith("LIBERADO")
        txt = "{} {:.1f} s: {} [{}]".format(x.get("item"), float(x.get("t") or 0), x.get("obs") or "", x.get("etapa") or "")
        if x.get("sev") in ("BLOCKER", "HIGH"):
            graves.append(txt)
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
