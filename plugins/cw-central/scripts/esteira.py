#!/usr/bin/env python3
"""Esteira de cortes do CW Studios (roda no servidor, usuário cw-esteira, conta Claude do CW Studios).

① vigia a pasta de entrada do podcast no Drive e prepara cada episódio novo UMA vez: cópia local, áudio, transcrição
  com tempo por palavra e o mapa do episódio (modelo barato, OpenRouter);
② quando alguém pede N cortes na página, um Claude escolhe os momentos e a lista vai para o editor conferir;
③ os cortes liberados são produzidos em paralelo (vários operários), cada um numa pasta própria;
④ cada corte aprovado no QC vai na hora para a Publicação (Drive "1. Para aprovar" + card).

Sem ninguém olhando: a cerca RECUSA (não pergunta) o que sair da pasta do trabalho.

  python3 esteira.py rodar            serviço (systemd cw-esteira)
  python3 esteira.py porteiro         hook PreToolUse dos Claudes da esteira
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
import central  # noqa: E402

HOME = Path.home()
DRIVE = Path(os.environ.get("CW_DRIVE", "/srv/drive"))
ENTRADA = DRIVE / "CW Cast - Cortes" / "1. ENVIE AQUI" / "Podcast (episódio inteiro)"
ENTRADA_REELS = DRIVE / "CW Cast - Cortes" / "1. ENVIE AQUI" / "Reels (câmera + tela)"     # FabI.Ano: uma pasta por reel
PRONTOS_REELS = DRIVE / "CW Cast - Cortes" / "_sistema (não mexer)" / "Prontos (antes da reorganização)" / "4. PRONTOS - Reels"   # só para não refazer os antigos
BASE = Path(os.environ.get("CW_ESTEIRA", HOME / "esteira"))
OPERARIOS = int(os.environ.get("CW_OPERARIOS", "3"))
TOKEN_CLAUDE = HOME / ".cw-cortes" / "estacao" / "claude-token"
CERCA = BASE / "cerca.json"
VIDEO = re.compile(r"\.(mp4|mov|mkv|m4v)$", re.I)
SAIDA_LOG = BASE / "esteira.log"


def log(*a):
    linha = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    print(linha, flush=True)


def srv(acao, **dados):
    return central.rpc("cw_esteira_srv", timeout=30, p_acao=acao, p_dados=dados)


def ffprobe_dur(arq):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(arq)], capture_output=True, text=True, timeout=120)
        return float(r.stdout.strip())
    except (ValueError, subprocess.TimeoutExpired):
        return None


def gravar_atomico(caminho, texto):
    """Grava ao lado e troca de uma vez: quem lê junto nunca pega o arquivo pela metade."""
    caminho = Path(caminho)
    tmp = caminho.with_name("{}.{}.{}.tmp".format(caminho.name, os.getpid(), threading.get_ident()))
    tmp.write_text(texto, encoding="utf-8")
    os.replace(tmp, caminho)


def tem_gpu():
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


# ------------------------------------------------------------------------------------------- ① vigia e preparo
_TAMANHOS = {}


def vigiar():
    """Registra brutos novos depois que o tamanho parou de mudar (upload terminado)."""
    if not ENTRADA.is_dir():
        return
    for arq in sorted(ENTRADA.iterdir()):
        if not arq.is_file() or not VIDEO.search(arq.name):
            continue
        try:
            tam = arq.stat().st_size
        except OSError:
            continue
        if tam < 50_000_000:
            continue
        if _TAMANHOS.get(arq.name) == tam:
            srv("registrar", arquivo=str(arq.relative_to(DRIVE)), nome=arq.stem, tamanho=tam)
        _TAMANHOS[arq.name] = tam


_REELS = {"ts": 0, "ligado": True}


def reels_ligado():
    """A linha de reels só recebe pastas novas enquanto houver um estilo de reels ativo (confere a cada 10 min)."""
    if time.time() - _REELS["ts"] > 600:
        estilos = srv("estilos")
        if isinstance(estilos, list):
            _REELS["ligado"] = any(e.get("linha") == "reels" for e in estilos)
            _REELS["ts"] = time.time()
    return _REELS["ligado"]


DIRETO = Path(os.environ.get("CW_ENTRADA_DIRETA", "/srv/cw-entrada"))   # (1.82.0) reels do WhatsApp que chegam direto, sem esperar o Drive


def direto_de(arquivo):
    """Cópia direta (WhatsApp → servidor) da pasta do reel, se chegou inteira: a pasta tem .pronto e o .drive com o caminho no Drive."""
    if not DIRETO.is_dir():
        return None
    for d in DIRETO.iterdir():
        try:
            if d.is_dir() and (d / ".pronto").is_file() and (d / ".drive").read_text(encoding="utf-8").strip() == arquivo:
                return d
        except OSError:
            continue
    return None


def vigiar_direto():
    """Registra na hora o reel que chegou direto (o .pronto só é gravado depois da cópia inteira); apaga cópias de mais de 2 dias."""
    if not DIRETO.is_dir() or not reels_ligado():
        return
    for d in DIRETO.iterdir():
        try:
            if not d.is_dir():
                continue
            if time.time() - d.stat().st_mtime > 2 * 86400:
                shutil.rmtree(d, ignore_errors=True)
                continue
            if not (d / ".pronto").is_file() or (d / ".registrado").exists():
                continue
            arquivo = (d / ".drive").read_text(encoding="utf-8").strip()
            if not arquivo.startswith(str(ENTRADA_REELS.relative_to(DRIVE)) + "/") or ".." in arquivo:
                continue
            tam = sum(f.stat().st_size for f in d.rglob("*") if f.is_file() and VIDEO.search(f.name))
            if tam:
                srv("registrar", arquivo=arquivo, nome=arquivo.rsplit("/", 1)[-1], tamanho=tam, linha="reels")
                (d / ".registrado").touch()
                log("reel chegou direto do WhatsApp:", arquivo.rsplit("/", 1)[-1])
        except (OSError, ValueError) as e:
            log("entrada direta:", e)


def vigiar_reels():
    """Cada pasta nova em "1. ENVIE AQUI/Reels" vira um reel do FabI.Ano (depois que os arquivos pararem de mudar).
    Pastas que já tinham pronto nos PRONTOS antigos são registradas como arquivadas (não reprocessa o que já foi feito)."""
    vigiar_direto()
    if not ENTRADA_REELS.is_dir() or not reels_ligado():
        return
    for pasta in sorted(ENTRADA_REELS.iterdir()):
        if not pasta.is_dir():
            continue
        try:
            arqs = [f for f in pasta.rglob("*") if f.is_file() and VIDEO.search(f.name)]
            tam = sum(f.stat().st_size for f in arqs)
        except OSError:
            continue
        if not arqs:
            continue
        chave = "reels:" + pasta.name
        if _TAMANHOS.get(chave) == tam:
            srv("registrar", arquivo=str(pasta.relative_to(DRIVE)), nome=pasta.name, tamanho=tam, linha="reels",
                arquivado=(PRONTOS_REELS / pasta.name).exists())
        _TAMANHOS[chave] = tam


def preparar_reel(ep):
    """Copia a pasta do reel (câmera + tela), transcreve a fala (a gravação mais longa com áudio) e manda para a produção."""
    eid = ep["id"]
    pasta = BASE / str(eid)
    bruto = pasta / "bruto"
    try:
        srv("episodio", id=eid, estado="preparando", etapa="copiando a pasta do reel", progresso=10)
        direto = direto_de(ep["arquivo"])
        for tentativa in range(4):   # o Drive montado às vezes falha no meio de um arquivo grande: tenta de novo
            if bruto.exists():
                shutil.rmtree(bruto)
            try:
                if direto:   # veio direto do WhatsApp: não espera o Drive
                    shutil.copytree(direto, bruto, copy_function=shutil.copyfile, ignore=shutil.ignore_patterns(".pronto", ".drive", ".registrado"))
                else:
                    shutil.copytree(DRIVE / ep["arquivo"], bruto, copy_function=shutil.copyfile)   # o Drive montado não aceita copiar atributos (dá erro 5)
                break
            except (OSError, shutil.Error) as e:
                if tentativa == 3:
                    raise
                log("cópia do reel", eid, "falhou, tentando de novo:", str(e)[:200])
                time.sleep(30 * (tentativa + 1))
        videos = sorted([f for f in bruto.rglob("*") if f.is_file() and VIDEO.search(f.name)], key=lambda f: ffprobe_dur(f) or 0, reverse=True)
        com_audio = [f for f in videos if subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(f)],
                                                         capture_output=True, text=True).stdout.strip()]
        principal = (com_audio or videos)[0]
        dur = ffprobe_dur(principal)
        srv("episodio", id=eid, etapa="transcrevendo a fala", progresso=40, duracao_s=round(dur or 0, 1))
        audio = pasta / "audio.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(principal), "-vn", "-ac", "1", "-ar", "16000", str(audio)], check=True)
        segs = transcrever_groq(audio, pasta, dur, lambda pct: srv("episodio", id=eid, progresso=pct))
        (pasta / "transcricao.json").write_text(json.dumps(segs, ensure_ascii=False))
        (pasta / "transcricao.txt").write_text("\n".join("[{}] {}".format(hms(s["inicio"]), s["texto"]) for s in segs), encoding="utf-8")
        (pasta / "material.txt").write_text("Fala principal (com áudio): {}\nTodos os vídeos da pasta:\n{}".format(
            principal, "\n".join("- {} ({:.0f} s)".format(f, ffprobe_dur(f) or 0) for f in videos)), encoding="utf-8")
        try:
            cortes = trechos_do_reel(eid, pasta, bruto, dur)
        except Exception:   # a escolha falhou: segue um reel do vídeo inteiro, como antes (o item da quantidade sai ❌ na conferência)
            log("escolha dos cortes do reel", eid, "falhou, seguindo com um reel só:", traceback.format_exc()[-400:])
            cortes = []
        srv("episodio", id=eid, estado="pronto", etapa="na produção do FabI.Ano", progresso=100)
        srv("reel_pronto", id=eid, **({"cortes": cortes} if cortes else {}))
        log("reel", eid, "pronto para editar" + (" (veio direto do WhatsApp)" if direto else ""))
        if direto:
            shutil.rmtree(direto, ignore_errors=True)
    except Exception as e:
        log("preparo do reel", eid, "falhou:", traceback.format_exc()[-600:])
        srv("episodio", id=eid, estado="erro", erro=str(e)[:500])


NUMEROS = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "três": 3, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8,
           "nove": 9, "dez": 10}
_NUM = r"(\d{1,2}|" + "|".join(NUMEROS) + r")"
QTD_CORTES = re.compile(r"\b" + _NUM + r"(?:\s*(?:a|ou|até|-|–)\s*" + _NUM + r")?\s+(?:cortes?|reels?|clipes?|shorts?)\b", re.I)
DURACAO = re.compile(r"(?:de\s+)?\d+\s*(?:s|seg\w*|min\w*)\b.*", re.I)


def cortes_pedidos(texto):
    """(1.86.0) Quantos cortes o briefing pede: (mínimo, máximo), ou None para um reel só. "4 a 5 cortes" = (4, 5)."""
    m = QTD_CORTES.search(texto or "")
    if not m:
        return None
    num = lambda x: int(x) if x.isdigit() else NUMEROS[x.lower()]
    a, b = sorted((num(m.group(1)), num(m.group(2) or m.group(1))))
    return (max(1, a), min(b, 10)) if b >= 2 else None


def item_sem_quantidade(item):
    """No corte de um vídeo com vários, o item "fazer 4 a 5 cortes, de 30 s a 1 min" vira só a duração (cada reel não faz 5 cortes)."""
    if not QTD_CORTES.search(item):
        return item
    d = DURACAO.search(item)
    return "Duração {}".format(d.group(0).strip(" .,;")) if d else None


SELECAO_REEL = """Você escolhe os trechos de um vídeo gravado por alguém do time da Cardápio Web (sistema para restaurantes e delivery)
para virar reels verticais. Nesta pasta: transcricao.txt (linhas com [hh:mm:ss]) e transcricao.json (tempo por palavra: "i" e "f"
em segundos). O vídeo tem {dur:.0f} s.
Pedido de quem mandou:
{briefing}
Escolha de {a} a {b} trechos (o maior número que o vídeo render bem), cada um com a duração pedida (sem duração no pedido: 30 a 60 s),
sem sobrepor e sem dois sobre a mesma ideia. Cada trecho faz sentido sozinho:
- GANCHO nos 3 primeiros segundos: começa na primeira palavra de uma frase forte; nunca em conectivo ("Mas…", "E aí…", "Então…")
  nem em referência ao que ficou fora ("como eu falei").
- PAYOFF (conclusão, número, conselho) dentro do trecho; o fim é a última palavra de uma frase fechada, com a ideia fechada.
- Teste do estranho: quem nunca viu o vídeo entende do primeiro ao último segundo.
A edição depois tira repetições, erros e respirações: conte a duração já pensando nessa limpeza.
Tempos EXATOS de transcricao.json (início = "i" da primeira palavra; fim = "f" da última).
Responda APENAS com JSON: {{"resumo": "1-2 linhas", "cortes": [{{"titulo": "...", "inicio": segundos, "fim": segundos,
"gancho": "primeira frase", "payoff": "a frase do arremate, copiada literalmente da transcrição", "motivo": "por que funciona"}}]}}"""


def trechos_do_reel(eid, pasta, bruto, dur):
    """(1.86.0) O briefing pediu vários cortes do vídeo: escolhe os trechos na transcrição, com as pontas ajustadas como no Titeu
    (frase, payoff, silêncio). Sem pedido de quantidade: [] (um reel do vídeo inteiro, como antes)."""
    arq = bruto / "BRIEFING.txt"
    briefing = arq.read_text(encoding="utf-8", errors="replace").strip() if arq.is_file() else ""
    qtd = cortes_pedidos(briefing)
    if not qtd or not dur:
        return []
    srv("episodio", id=eid, etapa="escolhendo os cortes pedidos", progresso=90)
    r = json_final(claude(SELECAO_REEL.format(dur=dur, briefing=briefing, a=qtd[0], b=qtd[1]), pasta, "opus", limite=1800))

    def valido(c):
        try:
            return 0 <= float(c["inicio"]) < float(c["fim"]) <= dur + 1
        except (KeyError, TypeError, ValueError):
            return False
    cortes = [c for c in r.get("cortes") or [] if valido(c)][:qtd[1]]
    if not cortes:
        raise RuntimeError("nenhum trecho válido: " + (r.get("resumo") or "")[:300])
    estruturar(eid, cortes)
    fim_por_ideia(eid, cortes, pasta)
    log("reel", eid, "dividido em", len(cortes), "cortes:", "; ".join((c.get("titulo") or "")[:40] for c in cortes))
    return [{"titulo": (c.get("titulo") or "Corte {}".format(i + 1))[:200], "inicio": round(max(0.0, float(c["inicio"])), 2),
             "fim": round(min(dur, float(c["fim"])), 2), "gancho": c.get("gancho"), "motivo": c.get("motivo")} for i, c in enumerate(cortes)]


def principal_do_reel(base):
    try:
        m = re.search(r"Fala principal \(com áudio\): (.+)", (base / "material.txt").read_text(encoding="utf-8"))
        if m and Path(m.group(1).strip()).is_file():
            return Path(m.group(1).strip())
    except OSError:
        pass
    import qc_reel
    return qc_reel.bruto_principal(base / "bruto")


def trecho_do_reel(c, base, pasta):
    """(1.86.0) Corte de um vídeo com vários: só o trecho da fala (com folga), a transcrição dele com o tempo a partir de 0 e o
    material. A edição e a conferência trabalham neste trecho, não no vídeo inteiro."""
    d = pasta / "trecho"
    fala = d / "fala.mp4"
    ini, fim = max(0.0, float(c["inicio"]) - 0.3), float(c["fim"]) + 0.3
    principal = principal_do_reel(base)
    if not principal:
        raise RuntimeError("não achei o vídeo da fala na pasta do reel")
    marca = d / "trecho.json"
    try:
        feito = json.loads(marca.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        feito = None
    if not fala.is_file() or feito != [ini, fim]:
        d.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(ini), "-i", str(principal), "-t", str(fim - ini),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                        str(fala)], check=True)
        marca.write_text(json.dumps([ini, fim]), encoding="utf-8")
    segs = []
    for sg in json.loads((base / "transcricao.json").read_text(encoding="utf-8")):
        ws = [dict(w, i=round(float(w["i"]) - ini, 2), f=round(float(w["f"]) - ini, 2)) for w in sg.get("palavras") or []
              if ini <= float(w["i"]) < fim]
        if ws:
            segs.append(dict(sg, inicio=ws[0]["i"], fim=ws[-1]["f"], texto=" ".join(w["p"].strip() for w in ws), palavras=ws))
    (d / "transcricao.json").write_text(json.dumps(segs, ensure_ascii=False), encoding="utf-8")
    (d / "transcricao.txt").write_text("\n".join("[{}] {}".format(hms(s["inicio"]), s["texto"]) for s in segs), encoding="utf-8")
    outros = [f for f in sorted((base / "bruto").rglob("*")) if f.is_file() and f != principal and f.name != "BRIEFING.txt"]
    (d / "material.txt").write_text(
        "Fala principal deste corte (já cortada: {:.1f}–{:.1f} s do vídeo original {}): {}\n".format(ini, fim, principal.name, fala)
        + ("Outros arquivos da pasta original, sem cortar (a tela gravada não está alinhada a este trecho: use só o que for do assunto):\n"
           + "\n".join("- {}".format(f) for f in outros) if outros else ""), encoding="utf-8")
    return {"bruto": d, "fala": fala, "transc": d / "transcricao.json", "transc_txt": d / "transcricao.txt", "material": d / "material.txt"}


MAPA = """Você recebe a transcrição de um episódio do CW Cast (podcast da Cardápio Web sobre gestão, marketing e finanças para
donos de restaurante e delivery), com o tempo [hh:mm:ss] no começo de cada linha. Devolva em markdown:
1. Quem fala e o tema geral (3 linhas).
2. Assuntos por bloco de tempo: [início–fim] assunto, em uma linha cada.
3. Até 40 frases fortes com o tempo exato (citação literal curta): números, histórias, opiniões polêmicas, conselhos práticos,
   viradas. Não invente nada que não esteja na transcrição."""


def hms(s):
    s = int(s)
    return "{:02d}:{:02d}:{:02d}".format(s // 3600, s % 3600 // 60, s % 60)


# o Whisper "corrige" a fala para a norma ("tá" vira "está", "pra" vira "para") e a legenda sai com palavras que ninguém disse
# (corte 79); o prompt mostra o jeito de falar do podcast e os nomes que ele erra
PROMPT_WHISPER = ("Podcast CW Cast, papo de dono de restaurante e delivery. Aí, tá bom, né? Pra gente, cê sabe, tô vendendo no iFood, "
                  "no Cardápio Web, no Anota AI. Faturamento, ticket médio, ROAS, CMV, motoboy, cupom, tá ligado?")


def transcrever_groq(audio, pasta, dur, aviso):
    """whisper-large-v3 na Groq (via função Ferramentas da central): pedaços de 10 min, 3 de cada vez. Devolve a lista de segmentos."""
    import base64
    from concurrent.futures import ThreadPoolExecutor
    import ferramentas_mcp
    pedaco, partes = 600, []
    dur = dur or ffprobe_dur(audio)   # sem duração só o primeiro pedaço (10 min) seria transcrito
    if not dur:
        raise RuntimeError("não consegui medir a duração do áudio para transcrever")
    total = int(dur // pedaco) + 1
    tmp = pasta / "pedacos"
    tmp.mkdir(exist_ok=True)
    feitos = [0]

    def um(k):
        arq = tmp / "p{:03d}.mp3".format(k)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(k * pedaco), "-t", str(pedaco), "-i", str(audio),
                        "-ac", "1", "-ar", "16000", "-b:a", "32k", str(arq)], check=True)
        if arq.stat().st_size < 2000:
            return k, {"segmentos": [], "palavras": []}
        for tentativa in range(5):
            try:
                r = ferramentas_mcp.chamar({"acao": "transcrever", "ferramenta": "groq", "modelo": "whisper-large-v3", "nome": arq.name,
                                            "audio_b64": base64.b64encode(arq.read_bytes()).decode(), "trabalho": "esteira",
                                            "prompt": PROMPT_WHISPER}, timeout=300)
                if r.get("erro"):
                    raise RuntimeError("{} {}".format(r["erro"], r.get("detalhe") or ""))
                break
            except Exception as e:
                if tentativa == 4:
                    raise
                limite = re.search(r"429|rate limit", str(e), re.I)   # limite por hora do Groq: 187 falhas até 28/10 com espera de 5–10 s
                time.sleep(60 * (tentativa + 1) if limite else 5 * (tentativa + 1))
        feitos[0] += 1
        try:   # o aviso de progresso fala com a central: se falhar, não conta como falha da transcrição
            aviso(20 + int(65 * feitos[0] / total))
        except Exception:
            pass
        return k, r

    with ThreadPoolExecutor(2) as ex:
        resultados = dict(ex.map(um, range(total)))
    segs = []
    for k in range(total):
        r, off = resultados[k], k * pedaco
        palavras = [{"p": (w.get("p") or "").strip(), "i": round(w["i"] + off, 2), "f": round(w["f"] + off, 2)} for w in r.get("palavras") or []]
        for sg in r.get("segmentos") or []:
            ini, fim = sg["inicio"] + off, sg["fim"] + off
            segs.append({"inicio": round(ini, 2), "fim": round(fim, 2), "texto": (sg.get("texto") or "").strip(),
                         "palavras": [w for w in palavras if ini - 0.05 <= w["i"] < fim + 0.05]})
    shutil.rmtree(tmp, ignore_errors=True)
    return segs


def preparar(ep):
    eid = ep["id"]
    pasta = BASE / str(eid)
    pasta.mkdir(parents=True, exist_ok=True)
    origem = DRIVE / ep["arquivo"]
    bruto = pasta / ("bruto" + origem.suffix.lower())
    try:
        srv("episodio", id=eid, estado="preparando", etapa="copiando o bruto do Drive", progresso=5)
        if not bruto.exists() or bruto.stat().st_size != origem.stat().st_size:
            # com o cache de leitura do rclone ligado (--vfs-cache-mode full), ler pelo Drive montado guarda o arquivo de novo no
            # mesmo disco: conta 2× o tamanho + folga (Pedro Leite, 34 GB, 16/11/2026: o disco chegava a 100%). Desde 24/11/2026
            # a montagem só guarda gravações (writes): conta 1×.
            try:
                montagem = subprocess.run(["pgrep", "-a", "rclone"], capture_output=True, text=True, timeout=5).stdout
            except Exception:
                montagem = "vfs-cache-mode full"
            fator = 2 if re.search(r"vfs-cache-mode[ =]full", montagem) else 1   # aceita --vfs-cache-mode full e =full
            gb, livre = origem.stat().st_size / 1e9, shutil.disk_usage(pasta).free / 1e9
            if livre < fator * gb + 10:
                raise RuntimeError("sem espaço no servidor para copiar {:.0f} GB: precisa de {:.0f} GB livres e tem {:.0f} GB. "
                                   "Exclua pastas antigas na aba Servidor e peça de novo".format(gb, fator * gb + 10, livre))
            for velho in list(pasta.glob("bruto.parcial")) + list(pasta.glob("bruto-copiando.tmp")):
                velho.unlink(missing_ok=True)   # sobra de cópia interrompida: ocupa disco e não pode virar o bruto
            tmp = pasta / "bruto-copiando.tmp"   # fora do glob("bruto.*"): ninguém pega a cópia pela metade
            try:
                shutil.copyfile(origem, tmp)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            tmp.replace(bruto)
        dur = ffprobe_dur(bruto)
        srv("episodio", id=eid, etapa="separando o áudio", progresso=15, duracao_s=round(dur or 0, 1))
        audio = pasta / "audio.wav"
        if not audio.exists():   # grava ao lado e só renomeia no fim: áudio interrompido não vira transcrição sem o final
            tmp_audio = pasta / "audio.parcial.wav"
            try:
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(bruto), "-vn", "-ac", "1", "-ar", "16000", str(tmp_audio)], check=True)
            except BaseException:
                tmp_audio.unlink(missing_ok=True)
                raise
            tmp_audio.replace(audio)
        transc = pasta / "transcricao.json"
        if not transc.exists() and os.environ.get("CW_TRANSCRICAO", "groq") == "groq":
            srv("episodio", id=eid, etapa="transcrevendo (whisper-large-v3 na Groq)", progresso=20)
            try:
                segs = transcrever_groq(audio, pasta, dur, lambda pct: srv("episodio", id=eid, progresso=pct))
                tmp = transc.with_suffix(".parcial")
                tmp.write_text(json.dumps(segs, ensure_ascii=False))
                tmp.replace(transc)
            except Exception as e:   # sem Groq (chave, limite, rede): transcreve aqui mesmo
                log("Groq falhou, transcrevendo no servidor:", e)
        if not transc.exists():
            from faster_whisper import WhisperModel
            gpu = tem_gpu()
            modelo = os.environ.get("CW_WHISPER", "large-v3" if gpu else "medium")
            srv("episodio", id=eid, etapa="transcrevendo ({}, {})".format(modelo, "placa de vídeo" if gpu else "processador"), progresso=20)
            m = WhisperModel(modelo, device="cuda" if gpu else "cpu", compute_type="float16" if gpu else "int8")
            segs, _ = m.transcribe(str(audio), language="pt", word_timestamps=True, vad_filter=True, condition_on_previous_text=False,
                                  initial_prompt=PROMPT_WHISPER)
            saida, ultimo = [], 0
            for s in segs:
                saida.append({"inicio": round(s.start, 2), "fim": round(s.end, 2), "texto": s.text.strip(),
                              "palavras": [{"p": w.word.strip(), "i": round(w.start, 2), "f": round(w.end, 2)} for w in (s.words or [])]})
                if dur and s.end - ultimo > 120:   # progresso a cada ~2 min de áudio
                    ultimo = s.end
                    srv("episodio", id=eid, progresso=20 + int(65 * s.end / dur))
            tmp = transc.with_suffix(".parcial")
            tmp.write_text(json.dumps(saida, ensure_ascii=False))
            tmp.replace(transc)
        segs = json.loads(transc.read_text())
        txt = pasta / "transcricao.txt"
        txt.write_text("\n".join("[{}] {}".format(hms(s["inicio"]), s["texto"]) for s in segs), encoding="utf-8")
        mapa = pasta / "mapa.md"
        if not mapa.exists():
            srv("episodio", id=eid, etapa="montando o mapa do episódio", progresso=90)
            try:
                import ferramentas_mcp
                r = ferramentas_mcp.chamar({"acao": "texto", "ferramenta": "openrouter", "modelo": "google/gemini-3.7-flash",
                                            "instrucao": MAPA, "texto": txt.read_text(encoding="utf-8"), "etapa": "mapa_bruto",
                                            "trabalho": "esteira-{}".format(eid)}, timeout=600)
                mapa.write_text(r.get("texto") or "", encoding="utf-8")
            except Exception as e:   # sem mapa a seleção ainda funciona (lê a transcrição)
                log("mapa falhou:", e)
        srv("episodio", id=eid, estado="pronto", etapa="pronto para cortar", progresso=100)
        log("episódio", eid, "pronto")
    except Exception as e:
        log("preparo do episódio", eid, "falhou:", traceback.format_exc()[-800:])
        srv("episodio", id=eid, estado="erro", erro=str(e)[:500])


# ------------------------------------------------------------------------------------------- estilos de edição
_ESTILOS = {"ts": 0}


def sincronizar_estilos():
    """Instala os estilos ativos como skills cw-estilo-<slug> (com fontes, sons, scripts...). A cada 10 min no máximo."""
    if time.time() - _ESTILOS["ts"] < 600:
        return
    _ESTILOS["ts"] = time.time()
    try:
        import kit
        estilos = srv("estilos") or []
        itens = [e["item"] for e in estilos if e.get("item")]
        manifesto = HOME / ".cw-cortes" / "estilos.json"
        try:
            antes = json.loads(manifesto.read_text())
        except (OSError, ValueError):
            antes = {}
        kit._instalar(itens, "cw-", manifesto)
        for it in itens:
            pasta = kit.CLAUDE / "skills" / ("cw-" + re.sub(r"[^a-z0-9-]+", "-", it["nome"].lower()).strip("-"))
            faltando = [a for a in it.get("anexos") or [] if not pasta.joinpath(a["caminho"]).exists()]
            if faltando:   # confere todos os arquivos do estilo, não só alguns
                log("baixando os arquivos do estilo", pasta.name, len(faltando), "faltando")
                kit._baixar_anexos(pasta, faltando)
                ainda = [a["caminho"] for a in faltando if not pasta.joinpath(a["caminho"]).exists()]
                if ainda:
                    log("estilo", pasta.name, "ainda sem", len(ainda), "arquivos:", ", ".join(ainda[:8]))
    except Exception as e:
        log("estilos:", e)


def receita(estilo, parte):
    """Trecho da receita do estilo: o cabeçalho (vale sempre) + a seção '## EPISÓDIO' ou '## CORTE'."""
    t = (estilo or {}).get("receita") or ""
    cab = t.split("\n## ")[0]
    sec = re.search(r"^## " + parte + r"[^\n]*\n(.*?)(?=^## |\Z)", t, re.S | re.M)
    apr = re.search(r"^## APRENDIZADOS[^\n]*\n(.*?)(?=^## |\Z)", t, re.S | re.M)   # aprendizados do editor valem sempre
    return (cab + ("\n" + sec.group(1) if sec else "") + ("\n\nAPRENDIZADOS DO EDITOR (siga sempre):\n" + apr.group(1) if apr else "")).strip()


def pasta_estilo(ep, estilo):
    """Pasta de trabalho do episódio num estilo. Versão em teste usa uma pasta própria (estilo-<slug>-v<N>)."""
    e = estilo or {}
    return BASE / str(ep["id"]) / ("estilo-" + (e.get("pasta") or e.get("slug") or "generico"))


def _ignorar_trabalho(raiz):
    """Ao copiar a pasta de outro estilo/versão: leva os scripts e o mapa de câmeras (work/eps), não os cortes e os finais."""
    raiz = str(raiz)

    def ignora(d, nomes):
        if d == raiz:
            return [n for n in nomes if n in ("saida", ".originais")]
        if d == os.path.join(raiz, "work"):
            return [n for n in nomes if n != "eps"]
        return []
    return ignora


def garantir_pasta_estilo(ep, estilo):
    """Estilo novo ou versão em teste ainda sem pasta neste episódio: copia a do estilo de partida e aplica os arquivos da versão."""
    W = pasta_estilo(ep, estilo)
    base = (estilo or {}).get("base_pasta")
    if not W.exists() and base:
        origem = BASE / str(ep["id"]) / ("estilo-" + base)
        if origem.is_dir():
            shutil.copytree(origem, W, ignore=_ignorar_trabalho(origem), symlinks=True)
    if not (W / "tools").exists():   # pasta preparada em outro servidor (ou perdida): monta de novo a partir da skill do estilo
        skills = HOME / ".claude" / "skills"
        montar = next((p for p in (skills / ("cw-estilo-" + ((estilo or {}).get("slug") or "")) / "scripts" / "montar_pasta.py",
                                   skills / "cw-estilo-cw-cast-timeu" / "scripts" / "montar_pasta.py") if p.exists()), None)
        if montar:
            W.mkdir(parents=True, exist_ok=True)
            r = subprocess.run([sys.executable, "-I", str(montar), str(W), "--sem-hooks"], capture_output=True, text=True, timeout=300)
            log("pasta do estilo montada de novo:", W, (r.stderr or r.stdout)[-200:])
    if W.exists():
        with _LOCK_ESTILO:   # dois operários na mesma pasta não reescrevem os scripts ao mesmo tempo
            aplicar_overrides(W, (estilo or {}).get("overrides") or {})
            whisper_preciso(W)
    return W


_LOCK_ESTILO = threading.Lock()


def whisper_preciso(W):
    """O transcribe.py do estilo vem com o Whisper medium, que erra o tempo das palavras (legenda adiantada, atrasada ou
    parada sobre silêncio). Com processador de sobra o padrão vira large-v3 (CW_WHISPER troca)."""
    t = Path(W) / "scripts" / "transcribe.py"
    modelo = os.environ.get("CW_WHISPER") or ("large-v3" if tem_gpu() or (os.cpu_count() or 0) >= 16 else "")
    if not modelo or not t.exists():
        return
    try:
        s = t.read_text(encoding="utf-8")
        novo = re.sub(r'("--model", default=")[\w.-]+(")', r"\g<1>" + modelo + r"\g<2>", s, count=1)
        if novo != s:
            gravar_atomico(t, novo)
            log("transcrição dos cortes com Whisper", modelo, "em", Path(W).name)
    except OSError as e:
        log("whisper_preciso:", e)


EDITAVEIS = re.compile(r"\.(md|json|txt|ya?ml|ass|css|py|sh)$", re.I)   # textos e scripts do pacote (a versão só vale depois do teste aprovado)


def aplicar_overrides(W, overrides):
    """Arquivos de texto do estilo trocados por uma versão ({caminho: conteúdo}). Guarda o original em .originais/ e
    devolve o original quando a versão deixa de trocar aquele arquivo (voltar versão funciona)."""
    W = Path(W)
    manifesto = W / ".originais" / "trocados.json"
    try:
        antes = set(json.loads(manifesto.read_text()))
    except (OSError, ValueError):
        antes = set()
    agora = set()
    for cam, conteudo in (overrides or {}).items():
        if not isinstance(conteudo, str) or ".." in Path(cam).parts or Path(cam).is_absolute() or not EDITAVEIS.search(cam):
            continue
        alvo, orig = W / cam, W / ".originais" / cam
        if alvo.exists() and not orig.exists():
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(alvo, orig)
        alvo.parent.mkdir(parents=True, exist_ok=True)
        if not alvo.exists() or alvo.read_text(encoding="utf-8", errors="replace") != conteudo:
            gravar_atomico(alvo, conteudo)
        agora.add(cam)
    for cam in antes - agora:   # a versão nova não troca mais este arquivo: volta o original
        orig = W / ".originais" / cam
        if orig.exists():
            shutil.copy2(orig, W / cam)
    if agora or antes:
        manifesto.parent.mkdir(parents=True, exist_ok=True)
        manifesto.write_text(json.dumps(sorted(agora)))


# ------------------------------------------------------------------------------------------- Claude sem ninguém olhando
def escrever_cerca():
    BASE.mkdir(parents=True, exist_ok=True)
    CERCA.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": "{} {} porteiro".format(sys.executable, Path(__file__).resolve())}]}]}}))


def cmd_porteiro():
    """Hook: usa a mesma avaliação da estação, mas o que pediria OK é recusado (não há ninguém para aprovar)."""
    pasta = os.environ.get("CW_EST_PASTA")
    try:
        dado = json.load(sys.stdin)
    except ValueError:
        dado = {}
    ferramenta, entrada = dado.get("tool_name") or "", dado.get("tool_input") or {}
    duro = False
    try:
        import estacao
        decisao, motivo = estacao.decidir(ferramenta, entrada, pasta) if pasta else ("ask", "sem pasta")
        duro = bool(estacao.ALVO.get("duro"))
    except Exception as e:
        decisao, motivo, duro = "ask", "não consegui avaliar ({})".format(e), True
    if decisao != "allow" and "cw-studios__gerar" in ferramenta:   # Higgsfield: liberado até o orçamento do lote
        # conta por lote (CW_EST_HIGGS_ARQ); a pasta do episódio é reaproveitada entre lotes e não serve de contador
        orc, cont = int(os.environ.get("CW_EST_HIGGS") or 0), Path(os.environ.get("CW_EST_HIGGS_ARQ") or Path(pasta or "/tmp") / ".higgs_usados")
        cont.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        trava_h = open(str(cont) + ".trava", "w")   # 3 Claude do mesmo lote contam juntos: lê e grava sob trava
        fcntl.flock(trava_h, fcntl.LOCK_EX)
        try:
            usados = int(cont.read_text() or 0) if cont.exists() else 0
        except ValueError:
            usados = 0
        try:
            sem_credito = time.time() - float((cont.parent / SEM_CREDITO.name).read_text()) < 1800   # no gancho, BASE não vale (CW_ESTEIRA=1)
        except (OSError, ValueError):
            sem_credito = False
        if sem_credito:
            motivo = "a conta do Higgsfield está sem créditos; siga sem gerar e diga nas notas que faltou crédito"
        elif usados < orc:
            gravar_atomico(cont, str(usados + 1))
            decisao, duro = "allow", False
        else:   # a mensagem diz a verdade: quem acabou foi o orçamento do lote, não a conta
            motivo = "o orçamento de Higgsfield deste lote acabou ({}/{} gerações); siga sem gerar e diga isso nas notas".format(usados, orc)
        trava_h.close()
    if decisao != "allow":
        # sem ninguém para aprovar: ler e rodar programas do fluxo (venv, vch, node) passa; gravar/apagar/mover fora da pasta
        # e tudo que é "duro" (mandar para fora, instalar, administrador, senha) é recusado
        mexe = re.match(r"^(gravar|mexer|apagar|mover|rm |rm$)", str(motivo))
        decisao = "deny" if duro or mexe else "allow"
    razao = "na esteira não pode: {}".format(motivo) if decisao == "deny" else "liberado na esteira"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decisao,
                                             "permissionDecisionReason": razao}}, ensure_ascii=False))


SEM_CREDITO = BASE / ".higgs" / "sem_credito"   # a conta do Higgsfield ficou sem crédito: pausa as gerações por 30 min


def matar_grupo(proc):
    """Mata o processo e todo o grupo dele (start_new_session): sem render órfão gastando CPU."""
    import signal
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_com_prazo(*popenargs, input=None, capture_output=False, timeout=3 * 3600, check=False, **kw):
    """subprocess.run da esteira: sempre com prazo (3 h se ninguém disser outro) e, no estouro, mata o grupo inteiro
    (o ffmpeg filho do render.py não fica órfão gastando CPU nem prende o operário para sempre)."""
    if capture_output:
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    if input is not None:
        kw.setdefault("stdin", subprocess.PIPE)
    kw.setdefault("start_new_session", True)
    with subprocess.Popen(*popenargs, **kw) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            matar_grupo(proc)
            try:
                proc.communicate(timeout=10)
            except Exception:
                pass
            raise subprocess.TimeoutExpired(proc.args, timeout)
        except BaseException:
            matar_grupo(proc)
            raise
        ret = proc.poll()
    if check and ret:
        raise subprocess.CalledProcessError(ret, proc.args, out, err)
    return subprocess.CompletedProcess(proc.args, ret, out, err)


subprocess.run = _run_com_prazo


def devolver_higgs(arq):
    """Desfaz a contagem de uma geração que a API recusou (o porteiro conta antes de saber se deu certo)."""
    try:
        p = Path(arq)
        p.write_text(str(max(0, int(p.read_text()) - 1)))
        log("geração do Higgsfield recusada pela API: não contou no orçamento do lote")
    except (OSError, ValueError):
        pass


class Parado(BaseException):
    """A produção pausou ou excluiu o corte na página (05/11/2026): o operário encerra o Claude e o render e pega o próximo.
    BaseException de propósito: os `except Exception` do caminho não engolem a parada."""


# consumo do Claude por corte (relatório dos agentes, 04/11/2026): cada operário soma o que as chamadas do corte gastaram
_CONSUMO = threading.local()


def _somar_consumo(ev):
    dados = getattr(_CONSUMO, "dados", None)
    if dados is None:
        return
    u = ev.get("usage") or {}
    for k, v in (("custo_usd", ev.get("total_cost_usd")), ("tokens_entrada", u.get("input_tokens")), ("tokens_saida", u.get("output_tokens")),
                 ("tokens_cache", (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)),
                 ("segundos_claude", (ev.get("duration_ms") or 0) / 1000.0), ("chamadas", 1)):
        if v:
            dados[k] = round(dados.get(k, 0) + float(v), 6)


def claude(prompt, pasta, modelo, ao_passo=None, limite=1800, extra_dirs=(), higgs=0, papel="video", trabalho="", higgs_lote=None):
    """Roda um Claude Code da esteira em 'pasta'. Devolve o texto final.
    modelo: "sonnet"/"opus"/"haiku" (ou "claude:sonnet"…) = conta Claude do CW Studios; "or:<id>" = modelo do OpenRouter pela
    ponte "llm" da central (a chave do OpenRouter fica só na central; o uso fica registrado por trabalho)."""
    modelo = (modelo or "sonnet").replace("claude:", "")
    openrouter = modelo.startswith("or:")
    if not openrouter and not TOKEN_CLAUDE.exists():
        raise RuntimeError("a conta Claude do CW Studios ainda não foi ligada na esteira (aba Esteira › ☁️)")
    cmd = [str(HOME / ".local/bin/claude"), "-p", prompt, "--output-format", "stream-json", "--verbose", "--model", modelo[3:] if openrouter else modelo,
           "--permission-mode", "default", "--settings", str(CERCA), "--add-dir", str(pasta)]
    for d in extra_dirs:
        cmd += ["--add-dir", str(d)]
    env = dict(os.environ, CW_EST_PASTA=str(pasta),
               CW_ESC_PASTA=str(pasta), CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1", CW_SERVIDOR="1",
               CW_ESTEIRA="1", CW_EST_HIGGS=str(higgs), CW_PAPEL=papel or "video")   # CW_ESTEIRA: abertura enxuta (só regras e lições do time)
    if higgs_lote:
        env["CW_EST_HIGGS_ARQ"] = str(BASE / ".higgs" / "lote-{}".format(higgs_lote))
    if openrouter:
        cfg, mid = central.config(), modelo[3:]
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.update(ANTHROPIC_BASE_URL=cfg["url"] + "/functions/v1/llm", ANTHROPIC_AUTH_TOKEN=cfg["token"], ANTHROPIC_API_KEY="",
                   ANTHROPIC_DEFAULT_OPUS_MODEL=mid, ANTHROPIC_DEFAULT_SONNET_MODEL=mid, ANTHROPIC_DEFAULT_HAIKU_MODEL=mid,
                   ANTHROPIC_SMALL_FAST_MODEL=mid, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   ANTHROPIC_CUSTOM_HEADERS="x-cw-trabalho: " + re.sub(r"[^\w .:/-]", "", trabalho or "esteira")[:80])
    else:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = TOKEN_CLAUDE.read_text().strip()
    proc = subprocess.Popen(cmd, cwd=str(pasta), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env,
                            encoding="utf-8", errors="replace", start_new_session=True)
    estourou = threading.Event()

    def relogio():   # o limite vale mesmo se o Claude ficar parado sem escrever nada (antes só era conferido a cada linha)
        if proc.poll() is None:
            estourou.set()
            matar_grupo(proc)
    timer = threading.Timer(limite, relogio)
    timer.daemon = True
    timer.start()
    fim, resultado, gerar_ids = time.time() + limite, "", set()
    try:
        for linha in proc.stdout:
            if time.time() > fim:
                matar_grupo(proc)
                raise RuntimeError("passou do tempo ({} min)".format(limite // 60))
            try:
                ev = json.loads(linha)
            except ValueError:
                continue
            if ev.get("type") == "user" and higgs_lote and gerar_ids:   # geração recusada pela API não gasta o orçamento do lote
                for c in (ev.get("message") or {}).get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in gerar_ids:
                        gerar_ids.discard(c.get("tool_use_id"))
                        txt = json.dumps(c.get("content"), ensure_ascii=False)
                        if c.get("is_error") or re.search(r"not_enough_credits|erro_envio|\"erro\"", txt):
                            devolver_higgs(env["CW_EST_HIGGS_ARQ"])
                        if "not_enough_credits" in txt:
                            SEM_CREDITO.parent.mkdir(parents=True, exist_ok=True)
                            SEM_CREDITO.write_text(str(time.time()))
                            log("Higgsfield SEM CRÉDITOS: gerações pausadas por 30 min")
            elif ev.get("type") == "assistant":
                for c in (ev.get("message") or {}).get("content") or []:
                    if c.get("type") != "tool_use":
                        continue
                    if "cw-studios__gerar" in (c.get("name") or ""):
                        gerar_ids.add(c.get("id"))
                    if ao_passo:
                        try:
                            import estacao
                            ao_passo(estacao.resumo_ferramenta(c.get("name", ""), c.get("input") or {})[:120])
                        except Exception:
                            pass
            elif ev.get("type") == "result":
                resultado = ev.get("result") or ""
                _somar_consumo(ev)
                if ev.get("is_error"):
                    raise RuntimeError("o Claude parou com erro: " + resultado[:300])
        proc.wait()
        if estourou.is_set():
            raise RuntimeError("passou do tempo ({} min)".format(limite // 60))
    finally:
        timer.cancel()
        matar_grupo(proc)   # leva junto o que o Claude deixou rodando (ffmpeg, render)
    return resultado


def json_final(texto):
    m = re.search(r"\{.*\}", texto or "", re.S)
    if not m:
        raise RuntimeError("o Claude não devolveu o JSON combinado: " + (texto or "")[-300:])
    return json.loads(m.group(0))


# ------------------------------------------------------------------------------------------- ② seleção
SELECAO = """Você é o selecionador de cortes da esteira do CW Studios (CW Cast, podcast da Cardápio Web para donos de restaurante e delivery).
Nesta pasta estão: transcricao.txt (linhas com [hh:mm:ss]), transcricao.json (tempo por palavra) e mapa.md (resumo do episódio).
Escolha os {n} MELHORES momentos para cortes verticais (Reels/Shorts/TikTok), seguindo a skill de cortes do kit do time se ela estiver
instalada (cw-kit-cortes-cwcast) e as lições do time que você recebeu.
Cada corte: entre 25 e 90 segundos (ideal 30 a 55), faz sentido sozinho e segue a ESTRUTURA DE CORTE VIRAL:
- GANCHO nos 3 primeiros segundos: começa na PRIMEIRA PALAVRA de uma frase que já é a ideia forte. Nunca abre com conectivo ou
  resposta solta ("Mas…", "E aí…", "Então…", "É, exato", "Sim"), pronome sem antecedente ("isso", "ele") nem referência ao que
  ficou fora ("como eu falei"). Se é uma resposta, a pergunta curta entra no corte.
- DESENVOLVIMENTO: exemplo, número ou história que sustenta o gancho. Nada de cortar no meio de uma lista ou entre a afirmação e
  a prova dela.
- PAYOFF (o arremate: conclusão, número final, punchline, conselho): o corte só termina DEPOIS dele. Escreva o payoff numa frase
  e confira que ele está dentro do trecho; sem payoff claro, o momento não serve.
- FIM na última palavra de uma frase fechada (ponto, interrogação ou exclamação), com a ideia fechada. Nunca termine em "e", "mas",
  "então", "porque", "que", "né", nem logo antes de "então…/porque…/ou seja…" que completa a ideia; nunca no meio de uma história
  ("Quantos trabalham? Um, dois…") nem no começo do próximo assunto.
- Teste do estranho: quem nunca viu o episódio entende do primeiro ao último segundo, sem nada de antes.
Sem dois cortes sobre a mesma ideia. Confira os tempos EXATOS em transcricao.json (início = "i" da primeira palavra, fim = "f" da
última palavra do payoff ou da frase que o fecha).
Pedido de quem pediu o lote: {instrucoes}
Responda APENAS com JSON: {{"resumo": "2-3 linhas sobre o episódio e o critério", "cortes": [{{"titulo": "...", "inicio": segundos,
"fim": segundos, "gancho": "primeira frase do corte", "payoff": "a frase do arremate, copiada literalmente da transcrição",
"motivo": "por que funciona"}}]}}"""


SELECAO_GLAUTIN = """

QUEM FALA: transcricao_glauton.txt (nesta pasta) é a mesma transcrição com cada linha marcada pela VOZ medida: [Glauton] ou
[outro]. Escolha só trechos com as linhas [Glauton]; depois da escolha a voz é medida de novo e o trecho que não for dele sai.
ESTES CORTES SÃO DO GLAUTIN, para o PERFIL PESSOAL do Glauton Santos (CEO da Cardápio Web): escolha SÓ momentos em que quem fala
é o Glauton, do começo ao fim do trecho (pergunta curta de quem entrevista no meio pode). Se ele não participa deste episódio,
responda com a lista vazia e diga no "resumo" que ele não aparece. Prefira o que soa como fundador falando: opinião forte, número
do setor, bastidor da empresa, decisão difícil, conselho para dono de restaurante. 30 a 60 s, uma ideia por corte, sem citar o
podcast nem pedir para seguir o canal."""


SELECAO_NANQUIM = """

FORMATO NANQUIM (cortes reflexivos em P&B, para outro dono de restaurante parar e se reconhecer). Vale ACIMA das regras gerais:
- Escolha só trechos com PESO EMOCIONAL: quedas (quebrar, fechar loja, dívida, sócio que saiu, pandemia, perder tudo), viradas
  (a primeira loja que deu certo, crescer do zero), momentos difíceis (solidão do dono, cansaço, família, medo de errar) e
  pensamentos/conselhos para outros donos (mentalidade, liderança, disciplina, propósito). Dica técnica, número de marketing ou
  explicação de ferramenta NÃO servem.
- O trecho tem começo, meio e fim próprios numa ideia só: abre na primeira palavra com uma frase que faz o espectador se colocar
  na história (pergunta direta ou frase forte, sem contexto antes), desenvolve com exemplos concretos, tem um ponto sentimental
  e FECHA a ideia (de preferência retomando a palavra do começo). Sem fim natural, não serve.
- Entre 35 e 60 segundos (os silêncios saem na edição, então o trecho bruto pode ter até ~70 s). Prefira cortar exemplos
  repetidos do meio a cortar o gancho, a virada ou o fechamento.
- Quem fala é UMA pessoa só, o trecho todo (convidado ou host contando a própria história): nada de pergunta do outro no meio,
  "uhum", "caramba" ou fala por cima. O corte termina antes da reação de quem ouve.
- TIPO de cada corte, decidido AGORA, pelo lugar onde a fala TERMINA:
  REFLEXIVO = termina na dor, no peso, na reflexão (sai em P&B, trilha contida);
  INSPIRADOR = termina na conquista, na ambição, na decisão de ir pra cima (sai em cor de filme, trilha épica).
  Queda que termina em virada/vitória é INSPIRADOR. PELO MENOS METADE dos cortes tem que ser INSPIRADOR, e na lista os tipos
  se alternam (nunca dois do mesmo tipo seguidos quando houver opção).
- INSPIRADOR precisa de pelo menos 3 destes recursos: (1) gancho que é uma declaração de guerra, uma ambição sem pedir desculpa
  ("eu não abri restaurante pra ser mais um"); (2) um adversário (o concorrente grande, o banco que negou, quem disse que não ia
  dar certo, a própria preguiça); (3) hipérbole que amplia a escala; (4) uma imagem forte que dá nome à ideia; (5) exemplos
  concretos que escalam; (6) antítese/repetição paralela ("não preciso que... / preciso que..."); (7) uma máxima citável;
  (8) fechamento circular. Temas bons: primeira loja que deu certo, sair do zero, ser o número 1 da cidade, disciplina, visão,
  liderança, voltar depois de quebrar, recusar o caminho fácil, padrão e excelência. Frase de coach sem história ("acredite em
  você") NÃO serve: o épico vem de uma pessoa real falando de uma coisa concreta.
- O "motivo" COMEÇA com o tipo entre colchetes ("[INSPIRADOR] ..." ou "[REFLEXIVO] ..."), depois o clima (queda, virada ou
  conselho), a frase da virada e, no INSPIRADOR, os recursos que ele tem (ex.: "recursos 1, 2, 7")."""


_LOCK_BRUTO = threading.Lock()


def garantir_bruto(ep):
    """Episódio cuja pasta foi limpa no servidor: copia o bruto do Drive e refaz o preparo antes de usar (Felipe, 10/11/2026)."""
    pasta = BASE / str(ep["id"])
    if ep.get("linha") == "reels" or (next(pasta.glob("bruto.*"), None) and (pasta / "transcricao.json").exists()):
        return
    if not ep.get("arquivo") or not (DRIVE / ep["arquivo"]).is_file():
        raise RuntimeError("o vídeo deste episódio não está mais no servidor nem no Drive ({}); envie o episódio de novo".format(ep.get("arquivo") or "sem arquivo"))
    with _LOCK_BRUTO:   # vários cortes do mesmo episódio chegam juntos: só um copia
        if not (next(pasta.glob("bruto.*"), None) and (pasta / "transcricao.json").exists()):
            log("episódio", ep["id"], "sem o bruto no servidor: copiando do Drive de novo")
            preparar(ep)
    if not next(pasta.glob("bruto.*"), None) or not (pasta / "transcricao.json").exists():
        raise RuntimeError("o vídeo deste episódio tinha saído do servidor e não consegui copiar do Drive de novo; veja o erro do episódio")


def texto_desempenho(linha):
    """(1.84.0) Os cortes desta linha que mais e menos deram view no Instagram: a escolha dos momentos aprende com o que funcionou."""
    try:
        d = srv("desempenho", linha=linha) or {}
    except Exception:
        return ""
    if int(d.get("n") or 0) < 6:
        return ""
    fmt = lambda xs: "\n".join("- \"{}\" (gancho: {}) — {} views{}".format(x.get("titulo"), x.get("gancho") or "—", x.get("views"),
                                                                       ", retenção {:.0f}%".format(float(x["ret"])) if x.get("ret") is not None else "") for x in xs)
    return ("\n\nO QUE JÁ FUNCIONOU NO INSTAGRAM (cortes desta linha nos últimos 4 meses; use como referência de tema e de gancho, "
            "sem copiar):\nMAIS VISTOS:\n{}\nMENOS VISTOS:\n{}").format(fmt(d.get("melhores") or []), fmt(d.get("piores") or []))


def selecionar(lote, ep, estilo=None):
    pasta = BASE / str(ep["id"])
    try:
        garantir_bruto(ep)
        sincronizar_estilos()
        prompt = SELECAO.format(n=lote["quantidade"], instrucoes=lote.get("instrucoes") or "(nenhum)")
        extra = []
        if estilo and "## EPISÓDIO" in (estilo.get("receita") or ""):
            W = pasta_estilo(ep, estilo)
            W.mkdir(parents=True, exist_ok=True)
            bruto = next(pasta.glob("bruto.*"))
            prompt += ("\n\nANTES de responder, prepare o episódio para o estilo escolhido (pasta de trabalho W = {}; bruto = {}; "
                       "transcrição = {}). Os cortes que você escolher vão ser produzidos nesse estilo:\n{}").format(
                W, bruto, pasta / "transcricao.txt", receita(estilo, "EPISÓDIO"))
            extra = [W]
        if formato_nanquim(estilo):
            prompt += SELECAO_NANQUIM.format(n=lote["quantidade"])
        voz_glauton = None
        if formato_glautin(estilo):
            voz_glauton = voz_da_pessoa(pasta, "glauton")
            prompt += SELECAO_GLAUTIN
        if formato_canal2(estilo) or formato_dark(estilo) or formato_nanquim(estilo):   # Zeca, Breu e Nanquim: momentos que os outros canais ainda não usaram
            usados = srv("trechos_usados", episodio=ep["id"], lote=lote["id"]) or []
            if usados:
                prompt += ("\n\nESTES TRECHOS JÁ FORAM USADOS em cortes do canal oficial: escolha momentos DIFERENTES, sem sobrepor nenhum deles "
                           "(segundos do episódio): " + json.dumps(usados))
        prompt += texto_desempenho(lote.get("linha") or "cortes")
        titeu = lote.get("linha") == "cortes" or (estilo or {}).get("slug") == "cw-cast-timeu" or formato_glautin(estilo)
        n_res = max(2, int(lote["quantidade"]) // 2) if formato_canal2(estilo) or formato_nanquim(estilo) or titeu else 0
        if n_res:   # Zeca, Nanquim e Titeu (Felipe, 16/11/2026): reservas para trocar os trechos em que quem fala não aparece na imagem
            prompt += ("\n\nDepois dos {n}, escolha mais {r} RESERVAS (momentos bons e diferentes, mesmo formato) na chave \"reservas\" do "
                       "JSON. Prefira trechos em que quem fala aparece no vídeo (o canal mostra a câmera do episódio).").format(n=lote["quantidade"], r=n_res)
        texto = claude(prompt, pasta, "opus", limite=2400, extra_dirs=extra)
        r = json_final(texto)
        def valido(c):   # um corte com "fim": null (ou texto) sai da lista sem derrubar o lote inteiro
            try:
                return float(c.get("fim")) > float(c.get("inicio"))
            except (TypeError, ValueError, AttributeError):
                return False
        cortes = [c for c in r.get("cortes") or [] if valido(c)]
        if not cortes:   # critério apertado num episódio já muito usado: pede de novo, aceitando o melhor possível
            log("seleção do lote", lote["id"], "veio vazia, pedindo de novo:", (r.get("resumo") or "")[:200])
            texto = claude(prompt + ("\n\nUMA TENTATIVA ANTERIOR NÃO TROUXE NENHUM CORTE (o que ela disse: {}). Traga os {} melhores momentos "
                                     "possíveis deste episódio, mesmo que alguns fiquem abaixo do ideal do formato, e diga no \"motivo\" de "
                                     "cada um o que falta. Lista vazia não serve.").format((r.get("resumo") or "sem explicação")[:600], lote["quantidade"]),
                           pasta, "opus", limite=2400, extra_dirs=extra)
            r = json_final(texto)
            cortes = [c for c in r.get("cortes") or [] if valido(c)]
        if not cortes:
            raise RuntimeError("nenhum corte válido na seleção, nem pedindo de novo: " + (r.get("resumo") or "")[:400])
        resumo = r.get("resumo") or ""
        estruturar(ep["id"], cortes)   # começo na frase, fim com a ideia fechada e o payoff dentro (17/11/2026)
        estruturar(ep["id"], [c for c in r.get("reservas") or [] if valido(c)])
        fim_por_ideia(ep["id"], cortes + [c for c in r.get("reservas") or [] if valido(c)], pasta)   # o sentido, não só a pausa
        if voz_glauton is not None:   # Glautin: só fica o trecho em que a fala é mesmo do Glauton (medida pela voz)
            cortes, r["reservas"], resumo = so_da_pessoa(voz_glauton, cortes, r.get("reservas") or [], int(lote["quantidade"]), resumo)
        if n_res:
            cortes, resumo = mapa_falante(pasta, cortes, [c for c in r.get("reservas") or [] if valido(c)], int(lote["quantidade"]), resumo,
                                          confia_close=formato_nanquim(estilo))
        srv("lista", lote=lote["id"], cortes=cortes, resumo=resumo)
        log("lote", lote["id"], "com", len(cortes), "cortes para conferir")
    except Exception as e:
        log("seleção do lote", lote["id"], "falhou:", traceback.format_exc()[-600:])
        srv("lote", id=lote["id"], estado="erro", erro=(str(e) or type(e).__name__)[:500])


def voz_da_pessoa(pasta, nome):
    """Glautin: [(t, semelhança)] da voz da pessoa no episódio inteiro (calculada uma vez e guardada) e a transcrição marcada
    [Glauton]/[outro] para a seleção. Sem a ficha da pessoa nesta máquina, ou se ela não fala no episódio, o lote para."""
    import pessoas
    f = pessoas.carregar(nome)
    if not f:
        raise RuntimeError("falta a ficha de voz e rosto do {} neste servidor (~/.cw-cortes/pessoas/{}.json)".format(nome.title(), nome))
    arq = pasta / "voz_{}.json".format(nome)
    try:
        serie = [tuple(x) for x in json.loads(arq.read_text(encoding="utf-8"))]
    except (OSError, ValueError):
        bruto = next(pasta.glob("bruto.*"))
        log("medindo a voz do", nome, "no episódio", pasta.name)
        serie = pessoas.voz_no_video(bruto, f)
        arq.write_text(json.dumps(serie), encoding="utf-8")
    total = pessoas.parte(serie, -1, 1e9) or 0
    if total < 0.03:
        raise RuntimeError("o {} não fala neste episódio (a voz dele aparece em {:.0%} da fala)".format(nome.title(), total))
    segs = json.loads((pasta / "transcricao.json").read_text(encoding="utf-8"))
    linhas = []
    for sg in segs:
        x = pessoas.parte(serie, float(sg["inicio"]), float(sg["fim"]))
        quem = "?" if x is None else nome.title() if x >= 0.5 else "outro"
        linhas.append("[{}] [{}] {}".format(hms(sg["inicio"]), quem, sg["texto"]))
    (pasta / "transcricao_{}.txt".format(nome)).write_text("\n".join(linhas), encoding="utf-8")
    log("voz do", nome, "em {:.0%} da fala do episódio".format(total))
    return serie


def so_da_pessoa(serie, cortes, reservas, n, resumo, nome="Glauton"):
    """Tira da lista o trecho em que a fala não é da pessoa (menos de pessoas.CORTE_MIN) e completa com as reservas que são."""
    import pessoas
    dele = lambda c: (pessoas.parte(serie, float(c["inicio"]), float(c["fim"])) or 0) >= pessoas.CORTE_MIN
    bons = [c for c in cortes if dele(c)]
    res = [c for c in reservas if dele(c)]
    fora = len(cortes) - len(bons)
    final = bons + res[:max(0, n - len(bons))]
    if fora:
        log("Glautin:", fora, "trecho(s) sem a voz do", nome, "tirado(s);", len(final) - len(bons), "reserva(s) no lugar")
        resumo = "{} trecho(s) escolhido(s) não eram do {} (medido pela voz) e saíram da lista.\n\n".format(fora, nome) + resumo
    if not final:
        raise RuntimeError("nenhum trecho escolhido é do {} pela voz: confira se ele fala neste episódio".format(nome))
    return final, res[max(0, n - len(bons)):], resumo


def mapa_falante(pasta, cortes, reservas, n, resumo, confia_close=False):
    """Zeca: confere cada trecho escolhido (e as reservas) no vídeo do episódio. Trecho em que quem fala não aparece na imagem
    (uma pessoa só na tela enquanto outra fala) troca por uma reserva boa; sem reserva, fica com o aviso no motivo. Se isso
    acontece em boa parte do episódio, o lote chega com o alerta no resumo (Felipe, 05/11/2026: Ep.6-005 foi descartado inteiro)."""
    from concurrent.futures import ThreadPoolExecutor
    bruto = next(pasta.glob("bruto.*"), None)
    if not bruto:
        return cortes, resumo
    todos = cortes + reservas
    with ThreadPoolExecutor(3) as ex:
        chk = list(ex.map(lambda c: checar_falante(bruto, float(c["inicio"]), float(c["fim"]), confia_close=confia_close), todos))
    ruim = lambda k: (chk[k] or 0) >= FORA_TUDO
    bons = [c for k, c in enumerate(cortes) if not ruim(k)]
    res_boas = [c for k, c in enumerate(reservas, len(cortes)) if not ruim(k)]
    ruins = [c for k, c in enumerate(cortes) if ruim(k)]
    final = bons + res_boas[:max(0, n - len(bons))]
    for c in ruins[:max(0, n - len(final))]:   # faltou reserva boa: o trecho fica, com o aviso
        c["motivo"] = "⚠ quem fala não aparece na imagem neste trecho. " + (c.get("motivo") or "")
        final.append(c)
    medidos = [k for k in range(len(todos)) if chk[k] is not None]
    nr = sum(1 for k in medidos if ruim(k))
    log("quem fala na seleção:", nr, "de", len(medidos), "trecho(s) com quem fala fora da imagem;", len(ruins), "corte(s) trocado(s) ou com aviso")
    if medidos and nr >= 0.4 * len(medidos):
        resumo = ("⚠ Neste vídeo, quem fala muitas vezes NÃO aparece na imagem ({} de {} trechos testados mostram só quem ouve). "
                  "A lista já evita esses trechos onde deu; confira antes de produzir.\n\n").format(nr, len(medidos)) + resumo
    return final, resumo


# ------------------------------------------------------------------------------------------- ③ produção e ④ entrega
PRODUCAO = """Você produz UM corte vertical da esteira do CW Studios (CW Cast), sem ninguém olhando: não pergunte nada, decida e
siga. Valem as regras e lições do time que você recebeu e o pedido abaixo.
Corte {cid}: do segundo {inicio:.2f} ao {fim:.2f} do episódio (bruto: {bruto}; transcrição com tempo por palavra: {transc}).
Título: {titulo}
Gancho sugerido: {gancho}
{ajuste}{higgs}
Pasta de trabalho do corte: {pasta}{w}

ESTILO DE EDIÇÃO:
{receita}

Responda APENAS com JSON: {{"aprovado": true|false, "motivo": "uma linha", "legenda_post": "legenda curta para o post",
"final": "caminho do vídeo final", "previa": "caminho de uma prévia leve (pode ser o próprio final)"}}"""


# ------------------------------------------------------------------------------------------- motor automático (estilo do Timeu)
# A parte mecânica do roteiro do Timeu roda como programa; o Claude entra uma vez (decisões editoriais) e só volta se um gate reprovar.
DECISAO_TIMEU = """Você é o editor do corte {cid} (CW Cast, estilo do Timeu), sem ninguém olhando. A parte mecânica já foi feita: na pasta
{W} existem work/{cid}/plan.json (rascunho com fonte, headline, gancho, câmeras, trilha), work/{cid}/transcript.txt,
work/{cid}/transcript.json e work/{cid}/sugestoes.json (candidatos e a lista "revisar").
Sua tarefa é SÓ a parte editorial, editando work/{cid}/plan.json:
- highlights (amarelos): leia só REGRAS_EDITORIAIS §3 e CRITERIOS C-10 em {ref}. {enfase}
- gancho: confira hook.duration e headline (no máximo 2 linhas de ~32 letras, quebra com |);
- foto do gancho (hook.media): {foto}
- {broll}
- P&B, punch, sfx e trilha conforme §6–§10 se fizer sentido.
{instrucoes}{ajuste}Valem as regras e lições do time. NÃO rode render, gates nem ferramentas de tempo (isso é automático). Seja direto: poucas leituras.
Responda APENAS com JSON: {{"ok": true, "notas": "uma linha do que decidiu"}}"""

CORRIGE_TIMEU = """O corte {cid} (CW Cast, estilo do Timeu) foi renderizado e os gates técnicos reprovaram. Pasta {W}:
work/{cid}/plan.json, work/{cid}/gates.json (o que falhou), transcript.json e a prévia saida/{cid}_rascunho.mp4.
Corrija SÓ a causa de cada FAIL (editando plan.json ou com o script indicado em RECEITAS_OPERACIONAIS §3 em {ref}),
sem refazer o corte. NÃO renderize nem rode os gates (é automático). Valem as regras do time.
Responda APENAS com JSON: {{"ok": true, "corrigiu": "uma linha"}}"""


class SemFalante(Exception):
    """Quem fala não aparece na imagem em boa parte do trecho (o vídeo do episódio mostra uma pessoa só): não vale produzir."""


FORA_TUDO = 0.93   # boca × voz dizendo "ninguém na tela fala" em quase o trecho todo = quem fala está mesmo fora da imagem.
# Medido (05/11/2026): microfone na frente da boca dá 75–85% (l19c05/06/08/10, cortes bons); o host falando com só os convidados
# na tela dá 96–100% (l20c01/03/04/05/11/13, descartados pelo time).


def fora_dos_planos(planos, dur, confia_close=False):
    """Parte (0–1) dos planos marcados "fora_de_quadro". confia_close: plano com UMA pessoa só na tela não conta (Nanquim:
    o close de quem conta a história; a boca × voz falhou com o Renan falando na imagem, lote 30, 05/11/2026)."""
    tot = sum(float(p["fim"]) - float(p["ini"]) for p in planos or []
              if p.get("estado") == "fora_de_quadro" and not (confia_close and len(p.get("rostos") or []) == 1))
    return min(1.0, tot / dur) if dur > 0 else None


def checar_falante(video, de=0.0, ate=None, tempo=900, confia_close=False):
    """Parte do trecho (0–1) em que há voz e ninguém na tela está falando (falante.py, boca × voz). None se não mediu."""
    try:
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(video), "--de", "{:.2f}".format(float(de or 0))]
                           + (["--ate", "{:.2f}".format(float(ate))] if ate else []), capture_output=True, text=True, timeout=tempo)
        res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except Exception as e:
        log("checagem de quem fala não rodou:", str(e)[:200])
        return None
    planos = res.get("planos") or []
    if not planos:
        return None
    dur = (float(ate) - float(de or 0)) if ate else max(float(p.get("fim") or 0) for p in planos)
    if confia_close:
        return fora_dos_planos(planos, dur, True)
    return min(1.0, sum(b - a for a, b in res.get("fora_de_quadro") or []) / dur) if dur > 0 else None


class Falhou(Exception):
    pass


# ------------------------------------------------------------------------------------------- fala travada
# Felipe, 04/11/2026: "o Zeca está cortando tudo". No lote 20 a etapa editorial rodou as ferramentas de tempo da receita e tirou
# até metade da fala (l20c05: 43 s → 22 s; sumiu "hoje a gente tem 50 funcionários… 28 mil hambúrgueres"). Os trechos já vêm
# decididos da parte mecânica: se uma etapa do Claude tirar fala, o código desfaz a etapa inteira e pede de novo sem tirar.
NAO_TIRE_FALA = ("\n\nA FALA ESTÁ TRAVADA: a tentativa anterior tirou falas do corte e foi desfeita pelo código. Não rode ferramentas de tempo "
                 "nem de decupagem e não tire nenhum trecho de work/{cid}/transcript.json: mude só o plan.json (gancho, destaques, imagens, "
                 "câmeras, sons). Isto vale acima da receita do estilo.")


def _fala(work):
    """Palavras ditas do corte (sem pontuação) e a duração somada dos trechos."""
    try:
        t = json.loads((work / "transcript.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], 0.0
    return ([re.sub(r"\W", "", (w.get("w") or "").lower()) for w in t.get("words") or []],
            sum(float(b) - float(a) for a, b in t.get("ranges") or []))


class GuardaFala:
    """Fotografa o corte antes de uma etapa do Claude; perdeu() diz se a etapa tirou fala, desfazer() volta como estava."""

    def __init__(self, work):
        self.work, self.arqs = work, {}
        for n in ("transcript.json", "transcript.txt", "plan.json"):
            try:
                self.arqs[n] = (work / n).read_bytes()
            except OSError:
                pass
        self.palavras, self.dur = _fala(work)

    def perdeu(self):
        import difflib
        depois, dur = _fala(self.work)
        if not self.palavras or not depois:
            return []
        sm = difflib.SequenceMatcher(None, self.palavras, depois, autojunk=False)
        sumiu = [w for op, i1, i2, j1, j2 in sm.get_opcodes() if op in ("delete", "replace")
                 for w in self.palavras[i1:i2][:max(0, (i2 - i1) - (j2 - j1))] if w]   # trocar a grafia não conta, tirar conta
        # tolera a decupagem mínima do estilo (gaguejo, palavra repetida colada): até 3 palavras ou 3%, e até 8% do tempo
        if len(sumiu) > max(3, int(0.03 * len(self.palavras))) or (self.dur and dur < self.dur * 0.92):
            return sumiu or ["({:.1f} s → {:.1f} s)".format(self.dur, dur)]
        return []

    def desfazer(self):
        for n, dados in self.arqs.items():
            (self.work / n).write_bytes(dados)


def com_fala_travada(etapa, work, cid, nome):
    """Roda uma etapa do Claude (etapa(extra) → resposta) sem deixar tirar fala: desfaz e repete uma vez com o aviso; se insistir, desfaz."""
    guarda = GuardaFala(work)
    resposta = etapa("")
    sumiu = guarda.perdeu()
    if not sumiu:
        return resposta
    log("fala travada no", cid, ":", nome, "tirou", len(sumiu), "palavra(s) (" + " ".join(sumiu[:12]) + ") — desfeito, pedindo de novo")
    guarda.desfazer()
    resposta = etapa(NAO_TIRE_FALA.format(cid=cid))
    sumiu = guarda.perdeu()
    if sumiu:
        log("fala travada no", cid, ":", nome, "insistiu em tirar", len(sumiu), "palavra(s) — desfeito, segue com o corte inteiro")
        guarda.desfazer()
    return resposta


# ------------------------------------------------------------------------------------------- ajuste cirúrgico
# Felipe, 28/10/2026: "sempre altera mais do que é pedido". O ajuste é dividido em itens, cada item ganha as ÁREAS que toca
# (e o trecho, se o editor disse o momento); o resto do plano fica TRAVADO: o código desfaz o que o Claude mexer fora disso.
AREAS = {   # área -> chaves do plan.json que ela pode mudar
    "broll": {"broll"},
    "gancho": {"headline", "hook"},
    "legenda": {"highlights", "captions", "caption_style", "legenda"},
    "enfase": {"enfase", "highlights", "pb", "punch"},
    "audio": {"fixes", "music", "audio", "sfx", "loudness"},
    "trilha": {"music"},
    "enquadramento": {"shots", "_base_shots", "punch", "zoom"},
    "fonte": {"font", "fonte", "caption_style"},
    "motion": set(),
}
LIVRE = {"corte", "outro"}   # mexe no tempo do corte ou não deu para entender: sem trava (como antes)
SEMPRE = {"fixes"}            # correções técnicas dos gates
ROTULOS = {"b-roll": "broll", "broll": "broll", "imagens": "motion", "motion": "motion", "legenda": "legenda", "headline": "gancho",
           "gancho": "gancho", "capa": "gancho", "áudio": "audio", "audio": "audio", "trilha": "trilha", "enquadramento": "enquadramento",
           "câmera": "enquadramento", "corte": "corte", "início/fim": "corte", "início": "corte", "inicio": "corte", "fim": "corte",
           "fonte": "fonte", "ênfase": "enfase", "outro": "outro"}   # a etiqueta "[início/fim]" da página chega partida no "/"
PALAVRAS_AREA = [
    ("broll", r"b-?\s?rolls?|v[íi]deo de apoio|inserts?"),
    ("motion", r"motion|anima[çc]|frases? na tela|texto na tela|tela cheia"),
    ("broll", r"\bfotos?\b|imagens?"), ("motion", r"\bfotos?\b|imagens?"),
    ("gancho", r"gancho|headline|t[íi]tulo|\bcapa\b|fotos? d[oae] (in[íi]cio|come[çc]o|abertura|capa)|primeira foto"),
    ("legenda", r"legenda|palavra|escrit|ortograf|amarel|destaque"),
    ("enfase", r"[êe]nfase|preto e branco|p&b|\bpb\b"),
    ("audio", r"[áa]udio|\bsom\b|volume|estour|chiad|ru[íi]do|\bvoz\b|efeito sonoro|sfx"),
    ("trilha", r"trilha|m[úu]sica"),
    ("enquadramento", r"enquadr|c[âa]mera|\bzoom|centraliz|rosto|cabe[çc]a|cortad[oa] na tela|aparece|quem (s[óo] )?(ouve|reage|fala|est[áa] falando)"),
    ("fonte", r"\bfonte|montserrat|tipografia|\bletra|@|arroba|\bperfil\b"),
    ("corte", r"come[çc]a|termina|\bfinal do|tir[ae]r? (a|essa|esta) fala|encurt|mais curto|dura[çc][ãa]o|corte seco|emenda"
              r"|finaliz|cortou (o que|a fala)|ia falar|ainda (fosse|ia) falar|pausa|repet(iu|indo|e) (a |as )?(frase|palavra)"),
]


def _seg(m, s):
    return int(m or 0) * 60 + int(s)


def itens_ajuste(texto):
    """[{pedido, areas, t0, t1}] a partir do texto do ajuste. Aceita a etiqueta da página "[área · 0:12] pedido"
    e, sem etiqueta, acha as áreas pelas palavras (sem nenhuma: "outro", sem trava)."""
    itens = []
    for linha in re.split(r"\n+|;\s*|(?:^|\s)\d+\)\s", texto or ""):
        linha = linha.strip(" -•\t")
        if not linha:
            continue
        areas, t0, t1 = set(), None, None
        m = re.match(r"\[([^\]]+)\]\s*(.*)", linha)
        corpo = linha
        if m:
            corpo = m.group(2) or linha
            for parte in re.split(r"[·,/]", m.group(1)):
                a = ROTULOS.get(parte.strip().lower())
                if a:
                    areas.add(a)
        tempos = ([_seg(a, b) for a, b in re.findall(r"\b(\d{1,2}):(\d{2})\b", linha)]
                  + [int(x) for x in re.findall(r"\b(\d{1,3})\s?(?:s|seg|segundos?)\b", linha, re.I)])
        if tempos:
            t0, t1 = min(tempos), max(tempos)
        if not areas:
            areas = {a for a, rx in PALAVRAS_AREA if re.search(rx, corpo, re.I)} or {"outro"}
        itens.append({"pedido": corpo, "areas": areas, "t0": t0, "t1": t1})
    return itens or [{"pedido": texto or "", "areas": {"outro"}, "t0": None, "t1": None}]


def areas_do_ajuste(itens):
    return set().union(*[i["areas"] for i in itens]) if itens else {"outro"}


LADO_RX = re.compile(r"\b(?:(esquerd[ao])|(direit[ao])|(?:pessoa|convidad[oa]|apresentadora?|host|o|a)\s+do\s+(?:meio|centro))\b", re.I)


def lados_pedidos(itens):
    """Lado de quem fala pedido pelo editor ("quem fala é a pessoa à esquerda", "[enquadramento · 0:12] o da direita"):
    [{"t0", "t1", "lado"}] com lado esquerda/direita/meio (t0/t1 None = o corte todo; t0 == t1 = o plano daquele momento).
    O recorte obedece sem passar pelo detector (Felipe, 09/11/2026: o pedido de lado era refeito pelo detector e saía igual).
    Ignora o lado negado ("nunca no meio das duas", "não é o da esquerda")."""
    out = []
    for i in itens or []:
        texto = i.get("pedido") or ""
        if "enquadramento" not in i["areas"] and not re.search(r"fala|aparece|pessoa|convidad|apresentador|host|recorte|c[âa]mera|\b[oa] d[ao] (?:esquerda|direita)\b",
                                                          texto, re.I):
            continue
        if re.search(r"\bmais (?:para|pra|à|a)\b|centraliz|ombro|\bcortad|\bborda|\bmeio da tela", texto, re.I):
            continue   # posição dentro do quadro ("ele tá mais para a esquerda, centraliza"), não quem fala: vai para o plano normal
        lados = set()
        for m in LADO_RX.finditer(texto):
            if re.search(r"\b(n[ãa]o|nunca|nem)\b[^.,;]{0,25}$", texto[:m.start()], re.I):
                continue
            lados.add("esquerda" if m.group(1) else "direita" if m.group(2) else "meio")
        if len(lados) == 1:
            out.append({"t0": i["t0"], "t1": i["t1"], "lado": lados.pop()})
    return out


NEGA_PESSOA = re.compile(r"n[ãa]o [ée] (?:ess[ae]|el[ae]|o|a|est[ae])\b[^.;]{0,40}(?:quem|pessoa|fala)|pessoa errada|"
                         r"mostr\w* (?:quem|a pessoa que) (?:n[ãa]o (?:est[áa] |t[áa] )?fal|s[óo] (?:ouve|escuta|reage))|"
                         r"quem (?:est[áa] |t[áa] )?falando [ée] (?:o|a) outr|(?:est[áa]|t[áa]) (?:s[óo] )?(?:ouvindo|escutando)", re.I)


def lados_negados(itens, pl):
    """(1.87.2) "não é essa pessoa quem está falando" (0:02), sem dizer o lado: vira o lado OPOSTO ao que estava na tela naquele
    momento, e o recorte obedece como um lado pedido. Antes o ajuste rodava o mesmo detector e saía igual (#84: 4 rodadas, l105c02–c05).
    Só vale com o momento marcado e plano aberto recortado num dos lados; lado ou papel dito no pedido mandam."""
    shots = sorted((pl or {}).get("shots") or [], key=lambda s: float(s.get("start") or 0))
    out = []
    for i in itens or []:
        texto = i.get("pedido") or ""
        if i.get("t0") is None or not NEGA_PESSOA.search(texto) or lados_pedidos([i]) or papeis_pedidos([i]):
            continue
        t = float(i["t0"])
        k = next((n for n in range(len(shots) - 1, -1, -1) if float(shots[n].get("start") or 0) <= t + 0.05), None)
        sh = shots[k] if k is not None else None
        cx = sh and sh.get("cx")
        if cx is None or sh.get("stack") or 0.4 <= float(cx) <= 0.6:
            continue   # close ou recorte no meio: trocar de lado não resolve
        # só o shot que o editor viu (não o plano de câmera todo: no #84 a mesma câmera aberta ia de 0 a 66 s e a troca valia o corte inteiro)
        fim = float(shots[k + 1].get("start") or 0) if k + 1 < len(shots) else float(i.get("t1") or t) + 3.0
        out.append({"t0": float(sh.get("start") or 0), "t1": max(fim, t + 0.5), "lado": "esquerda" if float(cx) > 0.5 else "direita"})
    return out


PAPEL_RX = re.compile(r"\b(?:(host|apresentador[a]?|anfitri[ãa]o|entrevistador[a]?)|(convidad[oa]|entrevistad[oa]|guest))\b", re.I)
MESMO_ROSTO = 0.55   # SFace entre episódios: a mesma pessoa deu 0,84–0,95 e pessoas diferentes ≤ 0,37 (mapas de 3 episódios, 12/11/2026)


def papeis_pedidos(itens):
    """Quem o editor pede na tela pelo PAPEL ("quem fala é o host, não o convidado"): [{"t0", "t1", "papel"}], papel host/convidado.
    Antes só o lado (esquerda/direita) virava alvo e "é o host" ia para o Claude, que mudava pouco ou nada (l46c03, l46c05).
    t0 None = o corte todo (vale onde essa pessoa fala e outra aparece); "no começo" = 0–6 s; "no final" = t0 −6 (os últimos 6 s).
    Se o pedido também diz o lado, o lado manda (lados_pedidos)."""
    out = []
    for i in itens or []:
        texto = i.get("pedido") or ""
        if "enquadramento" not in i["areas"] and not PEDE_QUEM.search(texto) and not re.search(
                r"aparec|na tela|mostr|recorte|\b[ée] (?:o|a) (?:host|apresentador|convidad|entrevistad)", texto, re.I):
            continue   # "o nome do convidado na legenda" não é pedido de quem aparece
        if lados_pedidos([i]) or re.search(r"\bmais (?:para|pra|à|a)\b|centraliz|ombro|\bcortad|\bborda|\bmeio da tela", texto, re.I):
            continue   # lado pedido manda; posição dentro do quadro não é troca de pessoa
        sim, nao = set(), set()
        for m in PAPEL_RX.finditer(texto):
            papel = "host" if m.group(1) else "convidado"
            (nao if re.search(r"\b(n[ãa]o|nunca|nem)\b[^.,;]{0,25}$", texto[:m.start()], re.I) else sim).add(papel)
        sim -= nao
        dito = re.search(r"quem\s+(?:est[áa]\s+|t[áa]\s+)?fal\w*\s+(?:é|e|era)\s+(?:o|a)\s+(\w+)|deveria\s+(?:aparecer|estar)\s+(?:o|a)\s+(\w+)", texto, re.I)
        dito = PAPEL_RX.match(dito.group(1) or dito.group(2)) if dito else None
        if dito:   # "aparece o host mas quem fala é o convidado": vale quem fala
            papel = "host" if dito.group(1) else "convidado"
        elif len(sim) == 1:
            papel = sim.pop()
        elif not sim and len(nao) == 1:
            papel = ({"host", "convidado"} - nao).pop()
        else:
            continue
        t0, t1 = i.get("t0"), i.get("t1")
        if t0 is None and re.search(r"come[çc]o|in[íi]cio|abertura", texto, re.I):
            t0, t1 = 0.0, 6.0
        elif t0 is None and re.search(r"\bfinal\b|\bfim\b", texto, re.I):
            t0, t1 = -6.0, None
        elif t0 is not None and (t1 is None or t1 - t0 < 1):
            t1 = t0 + 4.0   # um instante citado: a frase daquele momento
        out.append({"t0": t0, "t1": t1, "papel": papel})
    return out


def papeis_do_mapa(mapa):
    """{pessoa: "host"|"convidado"} no mapa do episódio. Host é o rosto que também está no mapa de OUTRO episódio (o time do
    CW Cast se repete, o convidado não). {} se não dá para saber (nenhum outro episódio, ou todos/ninguém reconhecido)."""
    import numpy as np
    mapa = Path(mapa)
    conf = papeis_confirmados(mapa)   # (1.84.0) o que o time confirmou na Central vale acima do palpite pelo rosto
    if conf:
        return conf
    try:
        pessoas = json.loads(mapa.read_text(encoding="utf-8")).get("pessoas") or []
    except (OSError, ValueError):
        return {}
    outros = []
    for f in mapa.parent.parent.glob("*/mapa_falantes.json"):
        if f.resolve() == mapa.resolve():
            continue
        try:
            outros += [p["rosto"] for p in json.loads(f.read_text(encoding="utf-8")).get("pessoas") or [] if p.get("rosto")]
        except (OSError, ValueError):
            continue
    if not outros or not pessoas:
        return {}
    O = np.array(outros, float)
    O /= np.linalg.norm(O, axis=1, keepdims=True)
    papeis = {}
    for p in pessoas:
        if p.get("rosto"):
            v = np.array(p["rosto"], float)
            papeis[p["id"]] = "host" if float((O @ (v / np.linalg.norm(v))).max()) >= MESMO_ROSTO else "convidado"
    return papeis if len(set(papeis.values())) == 2 else {}


def texto_entendido(itens, pessoas=()):
    """O que a esteira entendeu do pedido (vai para a etapa e para "mudanças" na Central, para o time ver antes de culpar o vídeo)."""
    quando = lambda a, b: ("o corte todo" if a is None else "últimos 6 s" if a < 0 else _mm(a) if b is None or b - a < 1
                           else "{}–{}".format(_mm(a), _mm(b)))
    partes = ["{} ({})".format("/".join(sorted(i["areas"])), quando(i["t0"], i["t1"])) for i in itens or []]
    partes += ["recorte: {} na tela ({})".format(p["papel"], "onde fala" if p["t0"] is None else quando(p["t0"], p["t1"])) for p in pessoas]
    partes += ["recorte: pessoa da {} ({})".format(l["lado"], quando(l["t0"], l["t1"])) for l in lados_pedidos(itens)]
    return "; ".join(partes)


def _sobrepor(segs, a, b, cx):
    """segs [(ini, fim, cx)] com [a, b) trocado por cx."""
    out = []
    for s0, s1, c in segs:
        if s1 <= a or s0 >= b:
            out.append((s0, s1, c))
            continue
        if s0 < a:
            out.append((s0, a, c))
        out.append((max(s0, a), min(s1, b), cx))
        if s1 > b:
            out.append((b, s1, c))
    return out


def chaves_livres(areas):
    if areas & LIVRE:
        return None   # sem trava
    return set(SEMPRE).union(*[AREAS.get(a, set()) for a in areas])


class Trava:
    """Fotografa plan.json / transcript.json / cenas_fluido.json antes do ajuste e desfaz o que mudar fora das áreas pedidas."""
    def __init__(self, work, itens):
        self.work, self.itens, self.areas = work, itens, areas_do_ajuste(itens)
        self.livres = chaves_livres(self.areas)
        self.antes = {n: self._ler(n) for n in ("plan.json", "transcript.json", "cenas_fluido.json")}

    def _ler(self, nome):
        try:
            return json.loads((self.work / nome).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _janelas_broll(self):
        js = [(i["t0"], i["t1"]) for i in self.itens if "broll" in i["areas"] and i["t0"] is not None]
        sem_tempo = any("broll" in i["areas"] and i["t0"] is None for i in self.itens)
        return None if sem_tempo or not js else js

    def aplicar(self):
        """Desfaz o que saiu da área. Devolve a lista do que foi desfeito (para o log)."""
        desfeito = []
        if self.livres is None:
            return desfeito
        antes, depois = self.antes["plan.json"], self._ler("plan.json")
        if isinstance(antes, dict) and isinstance(depois, dict):
            for k in set(antes) | set(depois):
                if k in self.livres or antes.get(k) == depois.get(k):
                    continue
                if k in antes:
                    depois[k] = antes[k]
                else:
                    depois.pop(k, None)
                desfeito.append(k)
            js = self._janelas_broll()
            if "broll" in self.livres and js and depois.get("broll") != antes.get("broll"):   # b-roll pedido num momento: só ali muda
                dentro = lambda b: any(a - 1.5 <= float(b.get("start") or 0) <= z + 1.5 for a, z in js)
                novo = [b for b in depois.get("broll") or [] if dentro(b)] + [b for b in antes.get("broll") or [] if not dentro(b)]
                novo.sort(key=lambda b: float(b.get("start") or 0))
                if novo != depois.get("broll"):
                    depois["broll"] = novo
                    desfeito.append("broll fora do momento pedido")
            (self.work / "plan.json").write_text(json.dumps(depois, ensure_ascii=False, indent=1), encoding="utf-8")
        ta, td = self.antes["transcript.json"], self._ler("transcript.json")
        if isinstance(ta, dict) and isinstance(td, dict) and ta != td:
            if "legenda" not in self.areas:
                (self.work / "transcript.json").write_text(json.dumps(ta, ensure_ascii=False), encoding="utf-8")
                desfeito.append("transcript")
            elif ta.get("ranges") != td.get("ranges"):
                td["ranges"] = ta.get("ranges")
                (self.work / "transcript.json").write_text(json.dumps(td, ensure_ascii=False), encoding="utf-8")
                desfeito.append("trechos do corte")
        return desfeito

    def reaproveitar_motion(self):
        """Motion (fotos/frases) fica como estava, a não ser que o pedido seja sobre ele ou mude o tempo do corte."""
        return self.livres is not None and "motion" not in self.areas and bool((self.antes["cenas_fluido.json"] or {}).get("cenas"))

    def resumo(self):
        """O que mudou de verdade (comparando com antes), em português curto, para o time conferir."""
        partes = []
        antes, depois = self.antes["plan.json"] or {}, self._ler("plan.json") or {}
        if antes.get("headline") != depois.get("headline"):
            partes.append("headline: \"{}\" → \"{}\"".format((antes.get("headline") or "").replace("|", " "), (depois.get("headline") or "").replace("|", " ")))
        if (antes.get("hook") or {}).get("media") != (depois.get("hook") or {}).get("media"):
            partes.append("foto do gancho trocada")
        ba = {(b.get("file"), b.get("start")) for b in antes.get("broll") or []}
        bd = {(b.get("file"), b.get("start")) for b in depois.get("broll") or []}
        if ba != bd:
            novos = sorted(float(s or 0) for f, s in bd - ba)
            partes.append("b-roll: {} novo(s){}{}".format(len(novos), " em " + ", ".join(_mm(t) for t in novos[:6]) if novos else "",
                                                         ", {} saiu(ram)".format(len(ba - bd) - len(novos)) if len(ba - bd) > len(novos) else ""))
        for k, nome in (("highlights", "destaques da legenda"), ("enfase", "ênfase"), ("music", "trilha")):
            if antes.get(k) != depois.get(k):
                partes.append(nome + " alterado")
        pos = lambda pl: sorted({(s.get("camera"), s.get("cx"), s.get("cy"), json.dumps(s.get("stack"))) for s in pl.get("_base_shots") or pl.get("shots") or []})
        if pos(antes) != pos(depois):   # zoom de ênfase (punch) é recalculado a cada render: não conta como mudança de enquadramento
            partes.append("enquadramento alterado")
        ta, td = self.antes["transcript.json"] or {}, self._ler("transcript.json") or {}
        if ta.get("ranges") != td.get("ranges"):
            partes.append("trechos do corte (início/fim/falas) alterados")
        elif ta != td:
            partes.append("texto da legenda corrigido")
        ca, cd = (self.antes["cenas_fluido.json"] or {}).get("cenas"), (self._ler("cenas_fluido.json") or {}).get("cenas")
        if ca is not None or cd is not None:
            partes.append("imagens/frases do motion mantidas" if ca == cd else "imagens/frases do motion refeitas")
        return "; ".join(partes) or "nada mudou no plano (mudança só no render ou no estilo)"


def _mm(t):
    return "{}:{:02d}".format(int(t) // 60, int(round(t)) % 60)


def texto_itens(itens):
    rot = {"broll": "b-roll", "gancho": "gancho/headline", "legenda": "legenda", "enfase": "ênfase", "audio": "áudio", "trilha": "trilha",
           "enquadramento": "enquadramento", "fonte": "fonte", "motion": "imagens/frases do motion", "corte": "início/fim/falas", "outro": "geral"}
    return "\n".join("{}. [{}{}] {}".format(n + 1, ", ".join(rot.get(a, a) for a in sorted(i["areas"])),
                                           (" · " + _mm(i["t0"]) + ("–" + _mm(i["t1"]) if i["t1"] != i["t0"] else "")) if i["t0"] is not None else "", i["pedido"])
                     for n, i in enumerate(itens))


AJUSTE_TIMEU = """Você é o editor do corte {cid} (CW Cast), sem ninguém olhando. O corte JÁ ESTÁ PRONTO e aprovado pelo time em tudo,
menos nos itens abaixo. Faça SÓ o que cada item pede, no trecho dito, e nada mais:
{itens}
Pasta {W}: work/{cid}/plan.json, work/{cid}/transcript.json/.txt; referências do estilo em {ref}.
TRAVADO: tudo o que não é das áreas acima (headline, gancho, destaques, ênfase, b-roll, trilha, enquadramento, trechos do corte) fica
exatamente como está; o código desfaz qualquer mudança fora das áreas pedidas, então não perca tempo com elas.
{extra}{prints}
NÃO renderize nem rode gates (é automático). Responda APENAS com JSON: {{"ok": true, "notas": "uma linha do que mudou em cada item"}}"""


def guardar_versao(final, cid):
    """Cópia do vídeo final e do plano desta versão (o time pode voltar para ela). Ficam só as 3 últimas do corte."""
    try:
        W = final.parent.parent
        pasta_v = final.parent / "versoes"
        pasta_v.mkdir(exist_ok=True)
        nome = "{}_{}".format(cid, time.strftime("%Y%m%d-%H%M%S"))
        copia = pasta_v / (nome + final.suffix)
        shutil.copyfile(final, copia)
        foto = pasta_v / nome
        foto.mkdir(exist_ok=True)
        for n in ("plan.json", "transcript.json", "cenas_fluido.json", "captions.ass", "captions_final.ass"):
            if (W / "work" / cid / n).exists():
                shutil.copyfile(W / "work" / cid / n, foto / n)
        velhas = sorted(pasta_v.glob(cid + "_*" + final.suffix))[:-3]
        for v in velhas:
            v.unlink(missing_ok=True)
            shutil.rmtree(pasta_v / v.stem, ignore_errors=True)
        return copia
    except Exception as e:
        log("versão do", cid, "não foi guardada:", e)
        return None


def partir_da_versao(c, work):
    """Ajuste começa do vídeo que o time está vendo (inclusive depois de "voltar à versão anterior")."""
    arq = Path(c.get("arquivo") or "")
    foto = arq.parent / arq.stem
    if arq.parent.name == "versoes" and foto.is_dir():
        for n in foto.iterdir():
            shutil.copyfile(n, work / n.name)
        return True
    return False


# ------------------------------------------------------------------------------------------- b-roll: vídeo e sem repetir
REGRAS_BROLL = ("REGRAS DO TIME PARA B-ROLL (obrigatórias): (1) b-roll é sempre VÍDEO com movimento de verdade (pessoas, mãos, vapor, "
    "câmera andando); nunca foto parada, nunca foto com zoom, nunca imagem convertida em mp4. (2) Nenhum b-roll se repete: cada insert "
    "é um arquivo e uma cena diferentes, e é proibido usar arquivo que já entrou em outro corte. (3) A cena mostra exatamente o que está "
    "sendo dito naquele trecho, num restaurante/delivery brasileiro real. (4) Sem tela de celular ou notebook com texto, número ou gráfico "
    "(a IA escreve letras sem sentido): se precisar de celular, mostre a pessoa e a reação, com a tela de costas; sem logo, marca ou pessoa real. "
    "Ritmo: um momento visual (b-roll ou P&B) em cada janela de 12 s depois do gancho, b-roll de 1,5–3 s; nunca nos últimos 2 s nem sobre frase de impacto. "
    "{pexels}Só use arquivo pronto de broll/ ou de {bib} se for vídeo com movimento, "
    "combinar com a fala e não estiver na lista de proibidos. Proibidos (já usados em outros cortes): {proibidos}.")

RITMO = """No corte {cid} (pasta {W}), work/{cid}/plan.json está sem MOMENTO VISUAL nestas janelas: {janelas}.
A regra do estilo é um momento visual a cada 12 s depois do gancho. Para CADA janela, ponha UM: um b-roll de VÍDEO de 1,5–3 s na fala que
cita algo mostrável daquela janela (veja work/{cid}/transcript.txt), ou, se a fala ali for uma frase de impacto sem nada mostrável,
P&B ("bw": true) no shot daquele trecho (crie um shot com o mesmo enquadramento começando na frase, se precisar).
Não mexa no resto do plano. {regras}
NÃO renderize nem rode gates. Responda APENAS com JSON: {{"ok": true, "notas": "o que pôs em cada janela"}}"""

TROCA_BROLL = """No corte {cid} (pasta {W}), estes b-rolls de work/{cid}/plan.json não podem ficar:
{lista}
Troque cada um por um VÍDEO NOVO, diferente de todos os outros, ligado ao que é falado naquele trecho (veja work/{cid}/transcript.txt),
mantendo start e dur. Se a lista citar a FOTO DO GANCHO, troque por outra foto que mostre a coisa concreta da headline (o motivo
diz o que faltou): {banco}gere no Higgsfield (realista, sem texto); abra a foto antes de usar; salve com nome novo em work/{cid}/ e troque
hook.media. {regras}
Mexa só nesses itens de "broll". NÃO renderize nem rode gates. Responda APENAS com JSON: {{"ok": true, "trocou": "uma linha"}}"""

BROLL_HIGGS = ("Gere no Higgsfield (cw-studios › gerar; SEM limite de gerações): uma imagem realista 9:16 sem texto em /higgsfield-ai/soul/v2/standard "
    "e anime com /kling-video/v2.6/pro/image-to-video (\"duration\": 5, número inteiro: só aceita 5 ou 10) com um prompt de AÇÃO (o que se "
    "move na cena); ou direto em /kling-video/v2.5-turbo/pro/text-to-video. Acompanhe com status e baixe o mp4 em broll/ com um nome que diga "
    "a cena. Se uma geração falhar, tente de novo (até 3 vezes). ")


def _bancos():
    """Quais bancos grátis o servidor tem (só confere se a chave existe; o valor nunca passa por aqui)."""
    return [n for n, k in (("Pexels", "PEXELS_API_KEY"), ("Pixabay", "PIXABAY_API_KEY")) if os.environ.get(k)]


def _pexels():
    """B-roll: filmagem real e grátis dos bancos ANTES de gerar com IA (pedido do Felipe, 28/10/2026). Com banco no servidor, o b-roll
    vem SÓ do banco (Felipe, 08/12/2026: o Higgsfield ficou sem crédito e não é preciso para b-roll); sem banco, gera no Higgsfield."""
    b = _bancos()
    if not b:
        return BROLL_HIGGS
    fb = AQUI / "fotos_banco.py"
    return ("PRIMEIRO procure FILMAGEM REAL e grátis no " + " e no ".join(b) + ": python3 -I {} search \"<cena em inglês>\" --video --orient any --n 10 "
            "(lista fonte:id, tamanho, duração e tags, sem baixar); baixe o escolhido com python3 -I {} get <fonte:id> --dest broll "
            "(é grátis, sem limite). Escolha pelas tags o que mostra a cena da fala; prefira vertical (o horizontal é reenquadrado); confira "
            "um quadro do mp4 antes de usar; o vídeo do banco também não pode repetir (vale a lista de proibidos). Tente outras palavras (até 4 buscas) "
            "antes de desistir. Se nada do banco servir, NÃO gere b-roll no Higgsfield: ponha P&B (\"bw\": true) no shot daquele trecho. ").format(fb, fb)


def foto_banco():
    """Foto do gancho e imagens genéricas: banco grátis antes do Higgsfield (devolve o texto do passo, ou vazio sem chave)."""
    if not _bancos():
        return ""
    return ("procure primeiro uma FOTO REAL e grátis ({}): python3 {} search \"<cena em inglês>\" --orient any --n 8 e baixe com "
            "python3 {} get <fonte:id> --dest <pasta> (devolve arquivo e crédito); abra a foto antes de usar. Só se nada servir, ").format(
                " e ".join(_bancos()), AQUI / "fotos_banco.py", AQUI / "fotos_banco.py")


def videos_banco():
    """Canal 2: b-roll em vídeo do banco grátis que o servidor tiver (hoje o Pixabay); sem chave nenhuma, só fotos."""
    if not _bancos():
        return "(este servidor não tem chave de banco de vídeos: use FOTO no lugar)"
    fb = AQUI / "fotos_banco.py"
    return ("vídeo grátis do " + " e do ".join(_bancos()) + ": python3 -I {} search \"<cena em inglês>\" --video --orient any --n 10 "
            "(lista fonte:id, tamanho, duração e tags, sem baixar); baixe o escolhido com python3 -I {} get <fonte:id> --dest broll/banco; confira um quadro "
            "(ffmpeg -ss 1 -i <mp4> -frames:v 1 broll/banco/q.jpg e abra com Read) antes de usar; prefira vertical ou cena centralizada.").format(fb, fb)


BROLL_REGISTRO = BASE / "broll_usados.json"   # sha256 do arquivo -> corte que usou (vale para todos os episódios)
IMAGEM = re.compile(r"\.(jpe?g|png|webp|gif|bmp|heic|tiff?)$", re.I)


_SHA = {}


def _sha_arq(p):
    """sha256 do arquivo, guardado por (caminho, tamanho, data) para não reler vídeo a cada conferência."""
    st = os.stat(p)
    chave = (str(p), st.st_size, st.st_mtime_ns)
    if chave not in _SHA:
        _SHA[chave] = _sha_calc(p)
    return _SHA[chave]


def _sha_calc(p):
    import hashlib
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for bloco in iter(lambda: f.read(1 << 20), b""):
            h.update(bloco)
    return h.hexdigest()


def _broll_do_plano(arq, W):
    try:
        itens = json.loads(Path(arq).read_text(encoding="utf-8")).get("broll") or []
    except (OSError, ValueError, AttributeError):
        return []
    saida = []
    for b in itens:
        f = str((b or {}).get("file") or "")
        if f:
            saida.append((b, Path(f) if os.path.isabs(f) else W / f))
    return saida


def _imagens_do_motion(arq, W):
    """(cena, caminho) de cada imagem do motion (cenas_fluido.json): foto e cada item de grade."""
    try:
        cenas = json.loads(Path(arq).read_text(encoding="utf-8")).get("cenas") or []
    except (OSError, ValueError, AttributeError):
        return []
    saida = []
    for c in cenas:
        for f in [c] + list(c.get("imagens") or []):
            nome = str((f or {}).get("imagem") or "")
            if nome:
                p = Path(nome) if os.path.isabs(nome) else next((x for x in (Path(arq).parent / nome, W / nome) if x.is_file()), W / nome)
                saida.append((c, f, p))
    return saida


def _foto_gancho(plan, W):
    try:
        m = str((json.loads(Path(plan).read_text(encoding="utf-8")).get("hook") or {}).get("media") or "")
    except (OSError, ValueError):
        return None
    return (Path(m) if os.path.isabs(m) else W / m) if m else None


def _arquivos_do_corte(pasta_corte, W):
    g = _foto_gancho(pasta_corte / "plan.json", W)
    return ([p for _, p in _broll_do_plano(pasta_corte / "plan.json", W)] + [p for _, _, p in _imagens_do_motion(pasta_corte / "cenas_fluido.json", W)]
            + ([g] if g else []))


def broll_usados_fora(W, cid):
    """{sha: corte} dos b-rolls que já entraram em OUTROS cortes: o registro geral + os planos dos outros cortes desta pasta."""
    try:
        usados = json.loads(BROLL_REGISTRO.read_text())
    except (OSError, ValueError):
        usados = {}
    usados = {h: v for h, v in usados.items() if v.get("corte") != cid}
    # todas as pastas de trabalho (outros episódios e estilos também: o Canal 2 e o CW Cast produzem ao mesmo tempo e o registro
    # só recebe o corte no fim da produção; a foto do gancho saiu repetida entre o Zeca e o Titeu, 02/11/2026)
    for outro in sorted(set(BASE.glob("*/*/work/l*c*/plan.json")) | set((W / "work").glob("l*c*/plan.json"))):
        nome = outro.parent.name
        if nome == cid or "_antigo_" in nome:
            continue
        Wo = outro.parent.parent.parent
        for p in _arquivos_do_corte(outro.parent, Wo):
            if p.is_file():
                usados.setdefault(_sha_arq(p), {"corte": nome, "arquivo": p.name})
    return usados


_RECUSADAS = {"ts": 0, "nomes": [], "temas": []}


def imagens_recusadas():
    """(1.84.0) Imagens que o time recusou num ajuste (banco de imagens da Central): nunca mais entram. Cache de 10 min."""
    if time.time() - _RECUSADAS["ts"] > 600:
        try:
            d = srv("imagens") or {}
            _RECUSADAS.update(ts=time.time(), nomes=[x.get("nome") for x in d.get("recusadas") or [] if x.get("nome")],
                              temas=["{} ({})".format(x.get("tema"), x.get("motivo") or "recusada") for x in d.get("recusadas") or [] if x.get("tema")][:40])
        except Exception:
            _RECUSADAS["ts"] = time.time()
    return _RECUSADAS


def nomes_broll_proibidos(W, cid):
    try:
        usados = sorted({v.get("arquivo") or "?" for v in broll_usados_fora(W, cid).values()})[:60]
    except Exception:
        usados = []
    rec = imagens_recusadas()
    return usados + ["{} (recusada pelo time)".format(n) for n in rec["nomes"][:60]]


def broll_parado(p):
    """True quando o 'vídeo' é foto: imagem, ou um mp4 em que quase nada se mexe (freezedetect)."""
    if IMAGEM.search(p.name):
        return True
    dur = ffprobe_dur(p) or 0
    if dur <= 0:
        return True
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(p), "-an", "-vf", "scale=320:-2,freezedetect=n=0.002:d=0.6",
                        "-f", "null", "-"], capture_output=True, text=True, timeout=300)
    inicios = [float(x) for x in re.findall(r"freeze_start: ([\d.]+)", r.stderr)]
    fins = [float(x) for x in re.findall(r"freeze_end: ([\d.]+)", r.stderr)]
    parado = sum((fins[i] if i < len(fins) else dur) - t for i, t in enumerate(inicios))   # parado até o fim não tem freeze_end
    return parado >= 0.8 * dur


def problemas_broll(W, cid, plan):
    fora, vistos, probs = broll_usados_fora(W, cid), {}, []
    recusadas = set(imagens_recusadas()["nomes"])
    for b, p in _broll_do_plano(plan, W):
        rot = "{} (em {:.1f} s)".format(b.get("file"), float(b.get("start") or 0))
        if not p.is_file():
            probs.append((b, rot + ": o arquivo não existe"))
            continue
        h = _sha_arq(p)
        if h in vistos:
            probs.append((b, rot + ": repete o b-roll " + vistos[h]))
        elif h in fora:
            probs.append((b, rot + ": já foi usado no corte " + str(fora[h].get("corte"))))
        elif p.name in recusadas:
            probs.append((b, rot + ": o time recusou esta imagem num ajuste"))
        elif broll_parado(p):
            probs.append((b, rot + ": é imagem parada, não vídeo"))
        vistos.setdefault(h, str(b.get("file")))
    g = _foto_gancho(plan, W)   # a foto do gancho também nunca repete a de outro corte (o time reclamou 3 vezes)
    if g and g.is_file() and _sha_arq(g) in fora:
        probs.append((None, "FOTO DO GANCHO ({}): já foi usada no corte {}".format(g.name, fora[_sha_arq(g)].get("corte"))))
    elif g and g.name in recusadas:
        probs.append((None, "FOTO DO GANCHO ({}): o time recusou esta imagem num ajuste".format(g.name)))
    return probs


def sem_imagem_repetida(cenas_arq, W, cid):
    """Cenas do motion sem imagem repetida no corte nem já usada em outro corte (grade fica com as que sobram, mínimo 2).
    Cena sem imagem (frase) passa como está."""
    fora, vistos, tirou = broll_usados_fora(W, cid), set(), []
    doc = json.loads(Path(cenas_arq).read_text(encoding="utf-8"))

    def boa(f):
        nome = str((f or {}).get("imagem") or "")
        p = Path(nome) if os.path.isabs(nome) else next((x for x in (Path(cenas_arq).parent / nome, W / nome) if x.is_file()), None)
        if not nome or not p:
            return True
        h = _sha_arq(p)
        if h in vistos or h in fora:
            tirou.append(p.name)
            return False
        vistos.add(h)
        return True

    saida = []
    for c in doc.get("cenas") or []:
        if c.get("imagens"):
            c["imagens"] = [f for f in c["imagens"] if boa(f)]
            if len(c["imagens"]) < 2:
                continue
        elif c.get("imagem") and not boa(c):
            continue
        saida.append(c)
    if tirou:
        log("motion do", cid, "sem imagem repetida:", ", ".join(tirou)[:400])
    return saida


# Estrutura do corte (Felipe, 17/11/2026: "cortou no meio da fala e finalizou o corte"). Regras tiradas de clippers abertos
# (supoclip, openshorts, podcli, ViralCutter; só as regras, nada de código) e adaptadas ao português:
# - fronteira de frase = pontuação final, ou silêncio >= 0,8 s depois de palavra que não é conectivo;
# - no fim: primeiro ESTENDE até a frase fechar; só recua se não fechar; nunca termina em conectivo/preposição/artigo;
# - se a fala seguinte (logo depois, sem pausa longa) começa com "então / porque / ou seja / só que..." é o arremate da ideia: entra;
# - no começo: a primeira palavra de uma frase; conectivo ou resposta solta no início ("Mas...", "É, exato.") sai se for curta;
# - o selecionador devolve o PAYOFF literal e o corte vai pelo menos até ele.
FECHA_RE = re.compile(r"[.?!…][\"')\]}»]*$")
SEM_FIM = set("e mas porque que então aí daí tipo né ou pois de do da dos das em no na nos nas pra pro para com por pelo pela o a os "
              "as um uma uns umas se quando como onde é".split())
ARREMATE = {"então", "porque", "aí", "daí", "inclusive", "senão", "mas", "por isso", "ou seja", "só que", "tanto que", "e aí",
            "e por isso", "e é por isso"}
INTERJ = {"ah", "é", "hã", "eh", "hum", "cara", "olha", "bom", "pô", "pois"}
FRACO_INICIO = {"mas", "e", "ou", "porque", "aí", "daí", "então", "isso", "aquilo", "ele", "ela", "eles", "elas", "sim", "exato",
                "verdade", "beleza", "tipo", "olha", "uhum", "é", "né"}
VOLTA_INICIO = ("como eu falei", "como eu disse", "como você falou", "como você disse", "aquilo que", "esse ponto", "voltando")


def _palavras_ep(ep_id):
    try:
        segs = json.loads((BASE / str(ep_id) / "transcricao.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return sorted((w for sg in segs for w in sg.get("palavras") or []), key=lambda w: float(w["i"]))


def _n(w):
    return re.sub(r"[^\wà-ú]+", "", (w.get("p") or "").strip().lower())


def fim_da_frase(ep_id, fim, teto=8.0, inicio=None, emenda=False, piso=None):
    """Fim do corte numa frase fechada, com a ideia fechada e com respiro (o time reclamou de "o final cortou o que a pessoa ia
    falar": cortes 30, 31, 47, 71 e o lote 66 do Glautin). Estende antes de recuar; puxa o arremate ("então…", "porque…");
    nunca termina em conectivo. O fim fica 0,35 s depois da última palavra, sem encostar na próxima."""
    ws = _palavras_ep(ep_id)
    if not ws:
        return fim
    I, F = (lambda k: float(ws[k]["i"])), (lambda k: float(ws[k]["f"]))
    gap = lambda k: I(k + 1) - F(k) if k + 1 < len(ws) else 9.0
    fecha = lambda k: FECHA_RE.search((ws[k].get("p") or "").strip()) is not None
    fronteira = lambda k: (fecha(k) or gap(k) >= 0.8) and _n(ws[k]) not in SEM_FIM

    def com_respiro(k):   # 0,35 s depois da palavra k, sem pegar o começo da próxima
        t = F(k) + 0.35
        if k + 1 < len(ws):
            t = min(t, I(k + 1) - 0.05)
        return round(max(t, F(k) + 0.05), 2)

    def ate_fechar(k, limite):   # a próxima fronteira a partir de k, sem passar de limite (None se não fecha)
        while k + 1 < len(ws) and F(k + 1) <= limite and not fronteira(k):
            k += 1
        return k if fronteira(k) and F(k) <= limite else None

    dentro = [k for k, w in enumerate(ws) if float(w["i"]) < fim - 0.02]
    if not dentro:
        return fim
    k = dentro[-1]   # última palavra que começou antes do fim (pode estar cortada no meio)
    minimo = (float(inicio) + 15.0) if inicio is not None else -1
    if piso is not None:   # o payoff: o fim nunca recua para antes dele
        minimo = max(minimo, float(piso) - 0.05)
    # 1) a frase em que o fim caiu: fechou ali; senão ESTENDE até fechar (antes recuava quando a frase "mal tinha começado" e
    #    cortava o arremate: l66c02 "Um, dois. | Ah, então você não está trabalhando no Google Ads."); só recua se não fechar
    if not fronteira(k) or F(k) > fim + 0.02:
        j = ate_fechar(k, fim + teto)
        if j is not None:
            k = j
        else:
            a = k
            while a > 0 and not fronteira(a - 1):
                a -= 1
            if a > 0 and F(a - 1) > minimo and fim - F(a - 1) <= 6.0:
                k = a - 1
            else:   # não fecha nem recuando pouco: não inventa um fim (com payoff, termina nele, com respiro)
                if piso is None:
                    return fim
                k = max(x for x in range(len(ws)) if F(x) <= float(piso) + 0.01 or x == 0)   # a última palavra do payoff
    # 2) pergunta solta no fim (ex.: "Foi quanto tempo?" do entrevistador depois da resposta): termina na resposta
    if (ws[k].get("p") or "").strip().endswith("?") and _n(ws[k]) not in ("né", "entendeu", "sabe", "certo", "viu"):
        a = k
        while a > 0 and not fronteira(a - 1):
            a -= 1
        if a > 0 and F(k) - I(a) <= 3.0 and F(a - 1) > minimo:
            k = a - 1
    # 3) o arremate: a fala continua logo depois com "então / porque / ou seja…" (l66c05 "engenheiros, entendeu? | Porque o
    #    engenheiro…"): vai até a frase seguinte fechar, até 2 vezes, dentro do teto (+4 s)
    for _ in range(2):
        if k + 1 >= len(ws) or gap(k) > 1.2:
            break
        n = k + 1
        while n < len(ws) - 1 and _n(ws[n]) in INTERJ and n - k <= 2:
            n += 1
        dois = _n(ws[n]) + (" " + _n(ws[n + 1]) if n + 1 < len(ws) else "")
        tres = dois + (" " + _n(ws[n + 2]) if n + 2 < len(ws) else "")
        if not (_n(ws[n]) in ARREMATE or dois in ARREMATE or tres in ARREMATE):
            break
        j = ate_fechar(n, fim + teto + 4.0)
        if j is None:
            break
        k = j
    # 3b) respiro: a pessoa emenda a frase seguinte sem pausa (< 0,3 s) e a voz fica até o último quadro ("continua finalizando no
    #     meio de alguma fala", lote 66): anda até a próxima fronteira com pausa de verdade (>= 0,35 s), no máximo 6 s
    if k + 1 < len(ws) and gap(k) < 0.3:
        j, limite = k + 1, F(k) + 6.0
        while j + 1 < len(ws) and F(j) <= limite and not (fronteira(j) and gap(j) >= 0.35):
            j += 1
        if fronteira(j) and gap(j) >= 0.35 and F(j) <= limite:
            k = j
    # 4) só quando o editor disse que o fim ficou cortado (emenda=True): a pessoa continua o raciocínio logo depois (corte 69:
    #    "plantada. É claro que…", pausa curta). Vai até o fim da próxima frase que fecha, dentro do teto.
    if emenda and k + 1 < len(ws) and gap(k) < 1.5:
        j = ate_fechar(k + 1, fim + teto)
        if j is not None:
            k = j
    return com_respiro(k)


def esticar_ultima_palavra(transcript, bruto, limiar=-32.0):
    """(1.87.1) A transcrição do trecho marca o fim da ÚLTIMA palavra de cada trecho cedo demais (CW Cast #84: "expedição" e
    "fora" acabavam 0,3 s antes da voz): a legenda saía antes da fala e a conferência acusava "palavra apagada". Se a voz
    continua GRUDADA na palavra até perto do fim do trecho, a palavra vai até onde a voz acaba. Voz depois de um silêncio
    é outra palavra (pode ter sumido de verdade): não mexe e a conferência continua avisando. Devolve quantas esticou."""
    import numpy as np
    arq = Path(transcript)
    tr = json.loads(arq.read_text(encoding="utf-8"))
    W_, n = tr.get("words") or [], 0
    for a, b in ((float(x), float(y)) for x, y in tr.get("ranges") or []):
        ws = [w for w in W_ if a - 0.02 <= float(w["src"]) < b]
        if not ws:
            continue
        w = max(ws, key=lambda w: float(w["src"]) + float(w["end"]) - float(w["start"]))
        fim_w = float(w["src"]) + float(w["end"]) - float(w["start"])
        if b - fim_w < 0.12:
            continue
        try:
            r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "{:.3f}".format(fim_w), "-t", "{:.3f}".format(b - fim_w),
                                "-i", str(bruto), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"], capture_output=True, timeout=60)
            s = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception:
            continue
        q = 160   # 10 ms
        k = len(s) // q
        if k < 3:
            continue
        db = 20 * np.log10(np.sqrt((s[:k * q].reshape(k, q) ** 2).mean(axis=1)) + 1e-9)
        if not (db[:4] > limiar).any():   # silêncio logo depois da palavra: a voz que vier é outra palavra
            continue
        j = 0
        while j < k and (db[j] > limiar or (db[j:j + 4] > limiar).any()):   # aceita 30 ms de vale (sílaba)
            j += 1
        mais = min(j * 0.01, b - fim_w - 0.02)
        if mais >= 0.05:
            w["end"] = round(float(w["end"]) + mais, 3)
            n += 1
    if n:
        arq.write_text(json.dumps(tr, ensure_ascii=False), encoding="utf-8")
    return n


def fim_no_silencio(ep_id, fim, piso=None, frente=2.0, tras=1.2):
    """O fim conferido no ÁUDIO do episódio (lote 70 do Glautin, 19/11/2026: "finaliza a grande maioria cortando a fala"; a
    conferência mediu voz a -34 dB no último instante). O tempo das palavras da transcrição do episódio erra por alguns décimos,
    então o fim calculado por ela cai com a voz ainda saindo. Aqui o fim vai para o começo do primeiro silêncio de verdade
    (>= 0,25 s perto do ruído da sala) até `frente` s depois (estende antes de recuar: recuar tira palavra); sem silêncio na frente, recua até `tras` s (nunca
    antes do payoff). Fica 0,25 s de respiro dentro do silêncio. Sem áudio ou sem silêncio por perto, devolve o fim como veio."""
    import numpy as np
    wav = BASE / str(ep_id) / "audio.wav"
    if not wav.exists():
        return fim, ""
    de = max(0.0, fim - 8.0)   # janela larga para medir o ruído da sala (as pausas) e o nível da fala
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "{:.3f}".format(de), "-t", "{:.3f}".format(fim - de + 4.0),
                            "-i", str(wav), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"], capture_output=True, timeout=60)
        a = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    except Exception:
        return fim, ""
    q = 320   # quadros de 20 ms
    n = len(a) // q
    if n < 20:
        return fim, ""
    db = 20 * np.log10(np.sqrt((a[:n * q].reshape(n, q) ** 2).mean(axis=1)) + 1e-9)
    p10, p90 = float(np.percentile(db, 10)), float(np.percentile(db, 90))
    if p90 - p10 < 8:   # sem contraste entre pausa e fala (trilha, ruído alto): não dá para medir
        return fim, ""
    limiar = p10 + 0.3 * (p90 - p10)   # podcast tem ruído de sala: a pausa fica perto do piso, não no silêncio absoluto
    mudo = db < limiar
    trechos, k = [], max(0, int((fim - tras - de) / 0.02))   # (início, duração) de cada silêncio >= 0,25 s, em s do episódio
    while k < n:
        if mudo[k]:
            j = k
            while j < n and mudo[j]:
                j += 1
            if (j - k) * 0.02 >= 0.25:
                trechos.append((de + k * 0.02, (j - k) * 0.02))
            k = j
        else:
            k += 1
    def no(t0, dur):
        return round(t0 + min(0.25, dur - 0.05), 2)
    # o fim já está num silêncio (a voz parou antes): fica onde está
    for t0, dur in trechos:
        if t0 <= fim - 0.1 and t0 + dur >= fim:
            return fim, ""
    frente_ok = [(t0, dur) for t0, dur in trechos if fim - 0.15 <= t0 <= fim + frente]
    if frente_ok:
        novo = no(*frente_ok[0])
        return novo, "fim no silêncio do áudio ({:.2f} → {:.2f} s)".format(fim, novo)
    piso_t = float(piso) if piso is not None else fim - tras
    atras = [(t0, dur) for t0, dur in trechos if piso_t - 0.05 <= t0 < fim - 0.15]
    if atras:
        novo = no(*atras[-1])
        return novo, "fim recuado para o silêncio do áudio ({:.2f} → {:.2f} s)".format(fim, novo)
    return fim, "fim sem silêncio no áudio por perto ({:.2f} s): voz pode estar cortada".format(fim)


def inicio_da_frase(ep_id, inicio, fim):
    """Começo sem abertura fraca: frase curta (até 6 palavras) que começa com conectivo/resposta solta ("Mas…", "É, exato.") ou que
    se refere ao que ficou fora ("como eu falei") sai, se o corte continuar com 15 s ou mais. Não "procura o começo da frase":
    a pontuação da transcrição do episódio é fraca e isso caía em pedaço de outra frase (teste no lote 66); o encaixe fino do
    início é do refinar_inicios.py do kit. Devolve (inicio, aviso)."""
    ws = _palavras_ep(ep_id)
    if not ws:
        return inicio, ""
    I = lambda k: float(ws[k]["i"])
    fecha = lambda k: FECHA_RE.search((ws[k].get("p") or "").strip()) is not None
    cand = [k for k, w in enumerate(ws) if float(w["i"]) >= inicio - 0.15]
    if not cand:
        return inicio, ""
    k = cand[0]
    inicio_novo = inicio
    aviso = ""
    for _ in range(3):   # abertura fraca e curta: pula a frase
        fim_fr = k
        while fim_fr + 1 < len(ws) and not fecha(fim_fr) and fim_fr - k < 12:
            fim_fr += 1
        texto = " ".join(_n(ws[x]) for x in range(k, fim_fr + 1))
        fraco = _n(ws[k]) in FRACO_INICIO or any(texto.startswith(v) for v in VOLTA_INICIO)
        if not fraco:
            break
        if fim_fr - k + 1 <= 6 and fecha(fim_fr) and fim_fr + 1 < len(ws) and fim - I(fim_fr + 1) >= 15:
            k = fim_fr + 1
            inicio_novo = round(max(0.0, I(k) - 0.1), 2)
        else:
            aviso = "começa com \"{}\" (abertura fraca, mas a frase é longa para pular)".format((ws[k].get("p") or "").strip())
            break
    return inicio_novo, aviso


def _achar_frase(ws, frase, de, ate):
    """Fim (s) da frase literal dentro de [de, ate], casando pelas últimas palavras (o selecionador copia da transcrição)."""
    alvo = [x for x in (re.sub(r"[^\wà-ú]+", "", p.lower()) for p in str(frase or "").split()) if x]
    if len(alvo) < 2:
        return None
    alvo = alvo[-5:]
    nomes = [_n(w) for w in ws]
    achou = None
    for k in range(len(ws) - len(alvo) + 1):
        if float(ws[k]["i"]) < de or float(ws[k]["i"]) > ate:
            continue
        if sum(nomes[k + x] == alvo[x] for x in range(len(alvo))) >= len(alvo) - 1 and nomes[k + len(alvo) - 1] == alvo[-1]:
            achou = float(ws[k + len(alvo) - 1]["f"])
    return achou


def estruturar(ep_id, cortes):
    """Logo depois da seleção: começo na frase, fim com a ideia fechada e o PAYOFF dentro do corte."""
    ws = _palavras_ep(ep_id)
    for c in cortes or []:
        try:
            ini, fim = float(c["inicio"]), float(c["fim"])
        except (KeyError, TypeError, ValueError):
            continue
        notas = []
        pf = _achar_frase(ws, c.get("payoff"), ini, fim + 25) if ws and c.get("payoff") else None
        if pf and pf > fim - 0.1:
            notas.append("fim estendido até o payoff ({:.1f} → {:.1f} s)".format(fim, pf))
            fim = pf
        elif c.get("payoff") and not pf:
            notas.append("payoff não achado na transcrição")
        novo_fim = fim_da_frase(ep_id, fim, teto=2.0 if pf else 8.0, inicio=ini, piso=pf)   # com payoff: termina nele
        novo_fim, nota_audio = fim_no_silencio(ep_id, novo_fim, piso=pf)   # a transcrição erra o tempo: confere no áudio
        if nota_audio:
            notas.append(nota_audio)
        novo_ini, aviso = inicio_da_frase(ep_id, ini, novo_fim)
        if aviso:
            notas.append(aviso)
        if abs(novo_ini - ini) > 0.05 or abs(novo_fim - float(c["fim"])) > 0.05:
            notas.append("pontas {:.1f}–{:.1f} → {:.1f}–{:.1f} s".format(ini, float(c["fim"]), novo_ini, novo_fim))
        c["inicio"], c["fim"] = novo_ini, novo_fim
        if notas:
            log("estrutura do corte", (c.get("titulo") or "")[:50], ":", "; ".join(notas))
    return cortes


FIM_IDEIA = """Você confere ONDE TERMINA cada corte de um podcast (vídeo curto para Reels). Para cada corte abaixo vem o fim da fala
com o marcador ⟂ no ponto em que o corte termina hoje, e o que é dito logo depois. A transcrição é automática: a pontuação é
fraca, não confie nela; leia o sentido.
O fim certo fecha a ideia do corte: a última frase está completa, não termina em conectivo ("e", "mas", "porque", "então"),
não anuncia algo que não entra ("o ponto importante que eu ia falar é…") e não deixa uma frase pela metade. Se fecha antes
do ⟂, recue; se a frase em curso só fecha depois, estenda até ela fechar (no máximo ~15 s); se no ⟂ já fecha, mantenha.
Responda APENAS com JSON: {{"fins": [{{"i": 0, "muda": true, "termina_em": "as últimas 4 a 8 palavras EXATAS da transcrição
onde o corte deve terminar", "porque": "curto"}}]}}. Com "muda": false, "termina_em" vazio.

{cortes}"""


def fim_por_ideia(ep_id, cortes, pasta):
    """A IA lê o fim de cada corte no contexto e diz onde a ideia fecha (lote 70 do Glautin, 19/11/2026: a regra de "frase
    fechada" acerta a pausa mas não o sentido; a pontuação da transcrição do episódio é fraca e o corte terminava em "…para a
    minha operação. E, e", ou em "o ponto importante que eu ia falar"). Uma chamada só para o lote; o fim vai para o silêncio
    do áudio depois da última palavra. Sem resposta, fica o fim das regras."""
    ws = _palavras_ep(ep_id)
    cortes = [c for c in cortes or [] if c.get("fim") is not None]
    if not ws or not cortes:
        return cortes
    blocos = []
    for i, c in enumerate(cortes):
        fim = float(c["fim"])
        antes = " ".join(w["p"] for w in ws if fim - 30 <= float(w["i"]) < fim - 0.02)
        depois = " ".join(w["p"] for w in ws if fim - 0.02 <= float(w["i"]) < fim + 25)
        blocos.append("CORTE {} — \"{}\"\n…{} ⟂ {}…".format(i, (c.get("titulo") or "")[:80], antes, depois))
    try:
        r = json_final(claude(FIM_IDEIA.format(cortes="\n\n".join(blocos)), pasta, "sonnet", limite=600))
    except Exception as e:
        log("fim pela ideia não rodou:", e)
        return cortes
    for f in r.get("fins") or []:
        try:
            i = int(f["i"])
            if not 0 <= i < len(cortes):   # -1 mexeria no último corte
                continue
            c = cortes[i]
        except (KeyError, TypeError, ValueError):
            continue
        if not f.get("muda") or not f.get("termina_em"):
            continue
        ini, fim = float(c["inicio"]), float(c["fim"])
        F = _achar_frase(ws, f["termina_em"], fim - 30, fim + 25)
        pf = _achar_frase(ws, c.get("payoff"), ini, fim + 25) if c.get("payoff") else None
        if F is not None and pf is not None and F < pf - 0.05:   # o payoff que estruturar garantiu continua dentro
            log("fim pela ideia de", (c.get("titulo") or "")[:40], "não aplicado: cortaria o payoff")
            continue
        if F is None or F < ini + 15 or F > fim + 16:
            log("fim pela ideia de", (c.get("titulo") or "")[:40], "não aplicado:", f.get("termina_em"), "(não achado ou fora do limite)")
            continue
        novo = fim_no_silencio(ep_id, F + 0.05, frente=1.0, tras=0.3)[0]
        log("fim pela ideia de", (c.get("titulo") or "")[:40], ": {:.1f} → {:.1f} s".format(fim, novo), "·", (f.get("porque") or "")[:120])
        c["fim"] = novo
    return cortes


def fala_do_episodio(ep_id, transcript):
    """Texto da transcrição do EPISÓDIO (outra transcrição) nos mesmos trechos do corte: referência para a revisão final da legenda."""
    try:
        segs = json.loads((BASE / str(ep_id) / "transcricao.json").read_text(encoding="utf-8"))
        ranges = json.loads(Path(transcript).read_text(encoding="utf-8")).get("ranges") or []
    except (OSError, ValueError):
        return ""
    ws = [w for sg in segs for w in sg.get("palavras") or []]
    return " ".join(w["p"] for w in ws if any(float(a) - 0.2 <= float(w["i"]) <= float(b) + 0.2 for a, b in ranges))


def montar_ficha(W, cid, plan, transcript):
    """A ficha do corte que o time vê ao lado da prévia (e edita): headline, foto, momentos visuais, trilha, legenda corrigida."""
    try:
        pl = json.loads(Path(plan).read_text(encoding="utf-8"))
        tr = json.loads(Path(transcript).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    work = Path(plan).parent
    try:
        cenas = json.loads((work / "cenas_fluido.json").read_text(encoding="utf-8")).get("cenas") or []
    except (OSError, ValueError):
        cenas = []
    try:
        legenda = json.loads((work / "transcript.final.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        legenda = []
    trilha_db = (pl.get("music") or {}).get("db")
    if trilha_db is None:
        try:
            m = re.search(r"Trilha: clipe (-?[\d.]+) dB", (work / "audio_relatorio.txt").read_text(encoding="utf-8"))
            trilha_db = float(m.group(1)) if m else None
        except (OSError, ValueError):
            trilha_db = None
    def mostra(b):   # o que a imagem mostra (do nome do arquivo) e em que fala entra; antes só a fala ("Caraca"), sem dizer a imagem
        nome = re.sub(r"^(pixabay|pexels|pxb|web|ia)_|_(vert_)?(pxb|pexels)?\d+$", "", Path(str(b.get("file") or "")).stem).replace("_", " ").strip()
        return (nome[:60] + (" · fala \"{}\"".format(b["palavra"]) if b.get("palavra") else "")) or (b.get("palavra") or "")
    mom = [{"t": round(float(b.get("start") or 0), 1), "dur": round(float(b.get("dur") or 0), 1), "tipo": "b-roll",
            "o_que": mostra(b)} for b in pl.get("broll") or []]
    mom += [{"t": round(float(x.get("start") or 0), 1), "tipo": "P&B", "o_que": "preto e branco"} for x in pl.get("shots") or [] if x.get("bw")]
    mom += [{"t": round(float(c.get("t0") or 0), 1), "dur": round(float(c.get("t1") or 0) - float(c.get("t0") or 0), 1), "tipo": "foto",
             "o_que": c.get("credito") or Path(str(c.get("imagem") or "")).stem.replace("_", " ")} for c in cenas if c.get("imagem") or c.get("imagens")]
    return {"headline": (pl.get("headline") or "").replace("|", " / "), "foto_gancho": Path(str((pl.get("hook") or {}).get("media") or "")).name,
            "duracao": round(float(tr.get("duration") or 0), 1), "momentos": sorted(mom, key=lambda x: x["t"]),
            "trilha": {"arquivo": Path(str((pl.get("music") or {}).get("file") or "")).stem, "db": trilha_db},
            "legenda_corrigida": [{"de": x["de"], "para": x["para"]} for x in legenda][:30]}


EDICOES_IA = {"momento_trocar", "momento_adicionar", "foto_gancho", "pedido"}


def itens_das_edicoes(ops):
    """Edições da Central → itens com área (para a trava e a conferência)."""
    area = {"headline": "gancho", "foto_gancho": "gancho", "momento_remover": "broll", "momento_trocar": "broll", "momento_adicionar": "broll",
            "pb_remover": "enquadramento", "trilha_volume": "trilha", "trilha_trocar": "trilha", "palavra": "legenda"}
    itens = []
    for o in ops or []:
        t = o.get("t")
        if o.get("tipo") == "pedido":
            itens += itens_ajuste(o.get("texto") or "")
        else:
            itens.append({"pedido": texto_edicao(o), "areas": {area.get(o.get("tipo"), "outro")}, "t0": float(t) if t is not None else None,
                          "t1": float(t) if t is not None else None})
    return itens


def texto_edicao(o):
    t = o.get("tipo")
    tm = " em {}".format(_mm(float(o["t"]))) if o.get("t") is not None else ""
    return {"headline": "headline: \"{}\"".format(o.get("texto")), "foto_gancho": "trocar a foto do gancho" + (": " + o["nota"] if o.get("nota") else ""),
            "momento_remover": "tirar o momento visual" + tm, "momento_trocar": "trocar o momento visual" + tm + (": " + o["nota"] if o.get("nota") else ""),
            "momento_adicionar": "pôr um momento visual" + tm + (": " + o["nota"] if o.get("nota") else ""), "pb_remover": "tirar o P&B" + tm,
            "trilha_volume": "trilha {} ".format("mais baixa" if float(o.get("delta") or 0) < 0 else "mais alta"),
            "trilha_trocar": "trocar a trilha" + (": " + o["nota"] if o.get("nota") else ""),
            "palavra": "legenda: \"{}\" → \"{}\"".format(o.get("de"), o.get("para")), "pedido": o.get("texto") or ""}.get(t, str(o))


def _sem_pont(x):
    return re.sub(r"\s+", "", re.sub(r"[.,!?;:…\"'“”]+", "", (x or "").lower()))


def trocar_na_legenda(tr, de, para):
    """Troca um texto da legenda por outro, de uma palavra ou de várias seguidas (o "R$19,90 $19" do corte 78 são duas palavras
    no transcript e a troca de palavra única nunca achava). Compara sem pontuação, maiúsculas e espaços; as palavras do trecho viram
    uma só (tempo do início da primeira ao fim da última). Devolve quantas vezes trocou."""
    ws, alvo, n, k = tr.get("words") or [], _sem_pont(de), 0, 0
    if not alvo:
        return 0
    while k < len(ws):
        junto, j = "", k
        while j < len(ws) and len(junto) < len(alvo):
            junto += _sem_pont(ws[j].get("w"))
            j += 1
        if junto == alvo and _sem_pont(ws[k].get("w")):
            pont = re.search(r"[.,!?;:…]+$", ws[j - 1].get("w") or "")
            novas = para.split()
            if pont and not re.search(r"[.,!?;:…]$", novas[-1]):
                novas[-1] += pont.group(0)
            if len(novas) == j - k:   # mesma quantidade: uma por uma, cada palavra no seu tempo
                for x, w in zip(ws[k:j], novas):
                    x["w"] = w
            else:   # quantidades diferentes: o tempo do trecho é dividido igual entre as palavras novas
                t0, t1 = float(ws[k].get("start") or 0), float(ws[j - 1].get("end") or ws[k].get("end") or 0)
                d = (t1 - t0) / len(novas)
                ws[k:j] = [dict(ws[k], w=w, start=round(t0 + q * d, 4), end=round(t0 + (q + 1) * d, 4)) for q, w in enumerate(novas)]
            n += 1
            k += len(novas)
            continue
        k += 1
    for i, w in enumerate(ws):
        if "i" in w:
            w["i"] = i
    return n


def legenda_tem(work, texto):
    """O texto aparece nas legendas que saíram no vídeo (captions_final.ass)? Sem pontuação nem espaços."""
    sai = _sem_pont(re.sub(r"^\d+:\d+\.\d ", "", legendas_que_sairam(work), flags=re.M).replace("\n", " "))
    return bool(sai) and _sem_pont(texto) in sai


def decisoes_editor(work):
    """O que o editor decidiu na Central e nenhuma etapa automática pode desfazer (work/<cid>/decisoes_editor.json).
    sem_visual: trechos [ini, fim] em que ele tirou b-roll/foto (antes "quem fala", ritmo e troca de repetido punham de volta,
    cortes 74, 78 e 79). trilha_db: volume da trilha que ele escolheu (o limite automático da trilha desfazia "mais alta")."""
    try:
        d = json.loads((Path(work) / "decisoes_editor.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _guardar_decisoes(work, d):
    (Path(work) / "decisoes_editor.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def _cruza(js, a, b, folga=0.2):
    return any(a < z - folga and b > x + folga for x, z in js)


def emendas_no_silencio(W, cid, plan):
    """(1.84.2) Emenda que corta palavra: em 14 cortes do Titeu e do Zeca (30/11), 12 de 97 emendas tinham voz dos dois
    lados do corte. Mede o volume do bruto em blocos de 10 ms, relativo à voz do próprio episódio (o limite fixo de -30 dB
    do kit não pegava falante mais baixo), e leva a emenda ao silêncio mais perto com o emenda.py do estilo (que anda
    legenda, planos, b-roll e trilha juntos). Sem silêncio por perto e com o pedaço tirado curto (< 0,8 s): junta os dois
    trechos em vez de cortar a palavra. Devolve o que mexeu."""
    import numpy as np
    ed = W / "scripts" / "emenda.py"
    if not ed.is_file():
        return []
    try:
        pl = json.loads(Path(plan).read_text(encoding="utf-8"))
        tr_p = W / pl["transcript"] if not os.path.isabs(pl["transcript"]) else Path(pl["transcript"])
        src = str(W / pl["source"]) if not os.path.isabs(pl["source"]) else pl["source"]
    except (OSError, ValueError, KeyError):
        return []

    def rngs():
        return [[float(a), float(b)] for a, b in json.loads(tr_p.read_text(encoding="utf-8"))["ranges"]]

    R0 = rngs()
    if len(R0) < 2:
        return []
    ini_a, fim_a = max(0.0, min(a for a, _ in R0) - 1.0), max(b for _, b in R0) + 1.0
    if fim_a - ini_a > 1800:   # trechos espalhados demais pelo episódio: não vale decodificar tudo
        return []
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "%.3f" % ini_a, "-t", "%.3f" % (fim_a - ini_a), "-i", src, "-vn", "-ac", "1",
                        "-ar", "16000", "-f", "s16le", "-"], capture_output=True, timeout=600)
    x = np.frombuffer(r.stdout, np.int16).astype(float) / 32768
    n_ = len(x) // 160
    if not n_:
        return []
    DB = 20 * np.log10(np.sqrt((x[:n_ * 160].reshape(n_, 160) ** 2).mean(1)) + 1e-9)   # 10 ms por bloco, desde ini_a

    def blocos(t0, dur):   # RMS em dB de cada 10 ms do bruto (do áudio lido uma vez só)
        j0 = max(0, int(round((t0 - ini_a) * 100)))
        return DB[j0:j0 + int(round(dur * 100))]

    def emenda(*a):
        r = subprocess.run([sys.executable, "-I", str(ed), str(plan), *[str(x) for x in a]], cwd=str(W), capture_output=True, text=True, timeout=120)
        return r.returncode == 0 and "OK" in (r.stdout + r.stderr)

    R = R0
    ref = blocos(R[0][0], min(20.0, R[0][1] - R[0][0]))
    voz = ref[ref > -50]
    if not len(voz):
        return []
    lim = float(np.percentile(voz, 50)) - 15   # "silêncio" = 15 dB abaixo da voz típica do episódio
    feitos, pulados, vezes = [], set(), {}
    for _ in range(40):
        R, acc, mexeu = rngs(), 0.0, False
        for i in range(len(R) - 1):
            acc += R[i][1] - R[i][0]
            b, a = R[i][1], R[i + 1][0]
            if abs(a - b) < 0.03 or round(acc, 2) in pulados:   # trechos contíguos: não há emenda de verdade
                continue
            fim, depois = blocos(b - 0.05, 0.05), blocos(b, 0.06)
            ini, antes = blocos(a, 0.05), blocos(a - 0.06, 0.06)
            corta_fim = len(fim) and fim.max() > lim and len(depois) and depois.max() > lim
            corta_ini = len(ini) and ini.max() > lim and len(antes) and antes.max() > lim
            if not (corta_fim or corta_ini):
                continue
            ok = False
            if corta_fim:   # novo fim: 40 ms quietos terminando em t, de b-0,15 a b+0,35 (de preferência depois)
                blk, t0 = blocos(b - 0.15, 0.5), b - 0.15   # 50 ms quietos antes do novo fim (o mesmo critério da medida)
                cands = [t0 + (j + 5) * 0.01 for j in range(len(blk) - 4) if blk[j:j + 5].max() < lim]
                cands = [t for t in cands if abs(t - b) > 0.015]
                cands = [t for t in cands if t < a - 0.02] if a > b else cands
                if cands:
                    t = min(cands, key=lambda t: (t < b - 0.005, abs(t - b)))
                    ok = emenda("estender", round(acc, 3), round(t, 3))
                    if ok:
                        feitos.append("fim {:.1f} s".format(acc))
            elif corta_ini:   # novo início: 40 ms quietos começando em t, de a-0,35 a a+0,15 (de preferência antes)
                blk, t0 = blocos(a - 0.35, 0.5), a - 0.35   # 50 ms quietos depois do novo início
                cands = [t0 + j * 0.01 for j in range(len(blk) - 4) if blk[j:j + 5].max() < lim]
                cands = [t for t in cands if abs(t - a) > 0.015]
                cands = [t for t in cands if t > b + 0.02] if a > b else cands
                if cands:
                    t = min(cands, key=lambda t: (t > a + 0.005, abs(t - a)))
                    ok = emenda("aparar_inicio", round(acc, 3), round(t, 3))
                    if ok:
                        feitos.append("início {:.1f} s".format(acc))
            if not ok and 0 < a - b < 0.8:   # fala corrida sem silêncio: devolve o pedaço curto em vez de cortar a palavra
                ok = emenda("juntar", round(acc, 3))
                if ok:
                    feitos.append("juntou {:.1f} s".format(acc))
            if ok:
                mexeu = True
                vezes[round(acc, 1)] = vezes.get(round(acc, 1), 0) + 1
                if vezes[round(acc, 1)] >= 2:   # a mesma emenda não anda mais de duas vezes (não fica oscilando)
                    pulados.add(round(acc, 2))
                break
            pulados.add(round(acc, 2))
        if not mexeu:
            break
    return feitos


def limpar_shots(work):
    """Tira planos de câmera que começam no fim do vídeo ou colados no anterior (o render para com "shot N com duracao
    zero/negativa" e o corte caía no modo Claude, sem o motion do Zeca: l20c06 e l20c08, 04-05/11/2026)."""
    try:
        plan, tr = work / "plan.json", work / "transcript.json"
        pl, t = json.loads(plan.read_text(encoding="utf-8")), json.loads(tr.read_text(encoding="utf-8"))
        dur = sum(float(b) - float(a) for a, b in t.get("ranges") or []) or float(t.get("duration") or 0)
        shots = pl.get("shots") or []
        if not dur or not shots:
            return 0
        bons = []
        for sh in sorted(shots, key=lambda x: float(x.get("start") or 0)):
            ini = float(sh.get("start") or 0)
            if bons and (ini >= dur - 0.25 or ini - float(bons[-1].get("start") or 0) < 0.1):
                continue
            bons.append(sh)
        if len(bons) != len(shots):
            pl["shots"] = bons
            plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        return len(shots) - len(bons)
    except (OSError, ValueError, TypeError) as e:
        log("limpar planos de câmera:", e)
        return 0


def respeitar_editor(work):
    """Tira do plano e do motion o visual que caiu num trecho que o editor esvaziou. Devolve o que tirou (para o log)."""
    js = decisoes_editor(work).get("sem_visual") or []
    if not js:
        return []
    tirados = []
    try:
        pl = json.loads((Path(work) / "plan.json").read_text(encoding="utf-8"))
        fica = [b for b in pl.get("broll") or [] if not _cruza(js, float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0))]
        if len(fica) < len(pl.get("broll") or []):
            tirados += ["b-roll em {:.1f} s".format(float(b.get("start") or 0)) for b in pl["broll"] if b not in fica]
            pl["broll"] = fica
            (Path(work) / "plan.json").write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
    except (OSError, ValueError):
        pass
    try:
        cf = Path(work) / "cenas_fluido.json"
        d = json.loads(cf.read_text(encoding="utf-8"))
        fica = [c for c in d.get("cenas") or [] if not _cruza(js, float(c.get("t0") or 0), float(c.get("t1") or c.get("t0") or 0))]
        if len(fica) < len(d.get("cenas") or []):
            tirados += ["imagem em {:.1f} s".format(float(c.get("t0") or 0)) for c in d["cenas"] if c not in fica]
            d["cenas"] = fica
            cf.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except (OSError, ValueError):
        pass
    return tirados


def conferir_edicoes(work, ops, antes_plan=None, cenas_antes=None):
    """Confere no plano que virou vídeo cada edição mecânica da Central (medido, não repetido). Devolve (ok, falhas) em texto."""
    work = Path(work)
    try:
        pl = json.loads((work / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ["plano do corte não abriu"]
    try:
        cenas = json.loads((work / "cenas_fluido.json").read_text(encoding="utf-8")).get("cenas") or []
    except (OSError, ValueError):
        cenas = []
    antes = antes_plan or {}

    def arquivos(plano, cs):   # (arquivo, início, fim) de cada visual: b-roll do plano e fotos do motion
        return ([(str(b.get("file")), float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0)) for b in plano.get("broll") or []]
                + [(str(c.get("imagem") or c.get("imagens")), float(c.get("t0") or 0), float(c.get("t1") or c.get("t0") or 0)) for c in cs])
    arqs, arqs_antes = arquivos(pl, cenas), arquivos(antes, cenas_antes or [])
    vis = [(float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0)) for b in pl.get("broll") or []]
    vis += [(float(c.get("t0") or 0), float(c.get("t1") or c.get("t0") or 0)) for c in cenas]
    ok, falhas = [], []
    for o in ops or []:
        t, txt = o.get("tipo"), texto_edicao(o)
        if t == "momento_remover" and o.get("t") is not None:
            x = float(o["t"]) + 0.3
            (falhas if any(a <= x <= b for a, b in vis) else ok).append(txt)
        elif t == "pb_remover" and o.get("t") is not None:
            (falhas if any(s.get("bw") and abs(float(s.get("start") or 0) - float(o["t"])) <= 0.6 for s in pl.get("shots") or []) else ok).append(txt)
        elif t == "headline":
            (ok if _sem_pont((pl.get("headline") or "").replace("|", " ")) == _sem_pont(o.get("texto")) else falhas).append(txt)
        elif t == "trilha_trocar" and antes:
            (ok if (pl.get("music") or {}).get("file") != (antes.get("music") or {}).get("file") else falhas).append(txt)
        elif t == "trilha_volume" and antes:
            a, d = float((antes.get("music") or {}).get("db") or -30), float((pl.get("music") or {}).get("db") or -30)
            (ok if (d < a if float(o.get("delta") or 0) < 0 else d > a) else falhas).append(txt)
        elif t == "palavra":
            (ok if legenda_tem(work, o.get("para")) else falhas).append(txt)
        elif t in ("momento_trocar", "momento_adicionar") and o.get("t") is not None:   # (1.83.0) antes só a conferência por imagem
            x = float(o["t"]) + 0.3
            agora = {f for f, a, b in arqs if a - 0.6 <= x <= b + 0.6}
            antes_ali = {f for f, a, b in arqs_antes if a - 0.6 <= x <= b + 0.6}
            (ok if agora and (t == "momento_adicionar" or agora - antes_ali) else falhas).append(txt)
        elif t == "foto_gancho" and antes:
            (ok if (pl.get("hook") or {}).get("media") != (antes.get("hook") or {}).get("media") else falhas).append(txt)
    return ok, falhas


def aplicar_edicoes_diretas(W, cid, plan, transcript, ops, ep_id):
    """Aplica no plano o que não precisa de IA. Devolve (feitas, pendentes_ia)."""
    pl = json.loads(Path(plan).read_text(encoding="utf-8"))
    tr = json.loads(Path(transcript).read_text(encoding="utf-8"))
    feitas, ia = [], []
    perto = lambda a, b: abs(float(a) - float(b)) <= 0.6
    dec = decisoes_editor(Path(plan).parent)
    for o in ops or []:   # pôr/trocar visual num trecho que ele tinha esvaziado: o trecho volta a aceitar imagem
        if o.get("tipo") in ("momento_adicionar", "momento_trocar") and o.get("t") is not None:
            dec["sem_visual"] = [j for j in dec.get("sem_visual") or [] if not (j[0] - 0.6 <= float(o["t"]) <= j[1] + 0.6)]
    for o in ops or []:
        t = o.get("tipo")
        if t == "momento_remover" and o.get("t") is not None:   # o trecho fica sem visual até o editor pedir outro ali
            vis = [(float(b.get("start") or 0), float(b.get("dur") or 0)) for b in pl.get("broll") or []]
            try:
                vis += [(float(c.get("t0") or 0), float(c.get("t1") or 0) - float(c.get("t0") or 0))
                        for c in json.loads((Path(plan).parent / "cenas_fluido.json").read_text(encoding="utf-8")).get("cenas") or []]
            except (OSError, ValueError):
                pass
            alvo = [(s, d) for s, d in vis if perto(s, o["t"])]
            for s, d in alvo or [(float(o["t"]) - 0.3, 2.8)]:
                dec.setdefault("sem_visual", []).append([round(s, 2), round(s + max(d, 0.5), 2)])
        if t in EDICOES_IA:
            ia.append(o)
        elif t == "headline" and (o.get("texto") or "").strip():
            txt = re.sub(r"\s+", " ", o["texto"].replace(" / ", "|")).strip()
            if "|" not in txt and len(txt) > 32:   # quebra em 2 linhas perto do meio
                meio = len(txt) // 2
                k = min((i for i, ch in enumerate(txt) if ch == " "), key=lambda i: abs(i - meio), default=None)
                txt = txt[:k] + "|" + txt[k + 1:] if k else txt
            pl["headline"] = txt[:80]
            feitas.append(o)
        elif t == "momento_remover" and o.get("t") is not None:
            antes = len(pl.get("broll") or [])
            pl["broll"] = [b for b in pl.get("broll") or [] if not perto(b.get("start") or 0, o["t"])]
            if len(pl["broll"]) < antes:
                feitas.append(o)
            else:   # pode ser foto do motion: some da lista de cenas
                try:
                    cf = Path(plan).parent / "cenas_fluido.json"
                    d = json.loads(cf.read_text(encoding="utf-8"))
                    n = len(d.get("cenas") or [])
                    d["cenas"] = [c for c in d.get("cenas") or [] if not perto(c.get("t0") or 0, o["t"])]
                    if len(d["cenas"]) < n:
                        cf.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
                        feitas.append(o)
                except (OSError, ValueError):
                    pass
                if o not in feitas:   # nem b-roll nem cena do motion naquele instante: a IA acha o que é
                    ia.append(o)
        elif t == "pb_remover" and o.get("t") is not None:
            for x in pl.get("shots") or []:
                if x.get("bw") and perto(x.get("start") or 0, o["t"]):
                    x.pop("bw", None)
                    if o not in feitas:
                        feitas.append(o)
            if o not in feitas:
                ia.append(o)
        elif t == "trilha_volume":
            mus = pl.setdefault("music", {})
            base = float(mus.get("db") or -30)
            mus["db"] = max(-40.0, min(-22.0, base + (-4 if float(o.get("delta") or 0) < 0 else 4)))
            mus.pop("vol", None)
            dec["trilha_db"] = mus["db"]   # o limite automático da trilha não desfaz o volume que o editor escolheu
            feitas.append(o)
        elif t == "trilha_trocar":
            atual = str((pl.get("music") or {}).get("file") or "")
            usadas = set()
            for outro in (W / "work").glob("l*c*/plan.json"):
                try:
                    usadas.add(str((json.loads(outro.read_text(encoding="utf-8")).get("music") or {}).get("file") or ""))
                except (OSError, ValueError):
                    pass
            opcoes = sorted(str(f.relative_to(W)) for f in (W / "assets" / "music").glob("*.mp3") if str(f.relative_to(W)) not in usadas | {atual})
            if opcoes:
                import random
                pl.setdefault("music", {})["file"] = random.choice(opcoes)
                feitas.append(o)
        elif t == "palavra" and (o.get("de") or "").strip() and (o.get("para") or "").strip():
            n = trocar_na_legenda(tr, o["de"], o["para"])
            if n:
                feitas.append(o)
                try:   # vira entrada do dicionário: não erra de novo
                    srv("glossario", certo=o["para"].strip()[:80], errados=[o["de"].strip()[:80]], obs="edição direta no corte " + cid)
                except Exception:
                    pass
            else:   # o texto não foi achado nas palavras: vai para a IA em vez de sumir (antes ficava "conferido" sem mudar nada)
                ia.append(o)
    Path(plan).write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
    Path(transcript).write_text(json.dumps(tr, ensure_ascii=False, indent=1), encoding="utf-8")
    _guardar_decisoes(Path(plan).parent, dec)
    return feitas, ia


RITMO_S = 12   # um momento visual por janela (era 10 s até 09/11/2026: o time tirava 1–5 momentos de quase todo corte)


def ritmo_faltando(plan, transcript):
    """Janelas de RITMO_S s (depois do gancho, até 2 s do fim) sem nenhum momento visual: b-roll ou P&B. Devolve [(início, fim)]."""
    try:
        pl = json.loads(Path(plan).read_text(encoding="utf-8"))
        dur = float(json.loads(Path(transcript).read_text(encoding="utf-8")).get("duration") or 0)
    except (OSError, ValueError, TypeError):
        return []
    ini = float((pl.get("hook") or {}).get("duration") or 0)
    marcas = [float(b.get("start") or 0) for b in pl.get("broll") or []] + [float(s.get("start") or 0) for s in pl.get("shots") or [] if s.get("bw")]
    faltam, t = [], ini
    vazios = decisoes_editor(Path(plan).parent).get("sem_visual") or []   # o editor tirou a imagem dali: o ritmo não põe de volta
    while t < dur - 4:   # janela final curta (menos de 4 s) não cobra
        fim = min(t + RITMO_S, dur - 2)
        if not any(t - 0.5 <= m < fim for m in marcas) and not _cruza(vazios, t, fim, 0):
            faltam.append((round(t, 1), round(fim, 1)))
        t += RITMO_S
    return faltam


def trilha_no_limite(W, cid, plan, trava=None):
    """Gate da trilha: o render às vezes deixa a trilha em −25 dB (o time reclamou de "música alta"). Acima de −27,5 dB de clipe,
    fixa music.db = −30 no plano (precedência do render) e pede outra prévia. Devolve True se mudou."""
    if trava and trava.livres is not None and not ({"audio", "trilha"} & trava.areas):
        return False
    if decisoes_editor(W / "work" / cid).get("trilha_db") is not None:   # volume escolhido pelo editor na Central
        return False
    try:
        rel = (W / "work" / cid / "audio_relatorio.txt").read_text(encoding="utf-8")
        m = re.search(r"Trilha: clipe (-?[\d.]+) dB", rel)
        pl = json.loads(Path(plan).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    mus = pl.get("music") or {}
    if not m or not mus or float(m.group(1)) <= -27.5 or mus.get("vol") is not None or float(mus.get("db", 0) or 0) <= -30:
        return False
    mus["db"] = -30
    pl["music"] = mus
    Path(plan).write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
    log("trilha do", cid, "estava em", m.group(1), "dB: fixada em −30 dB")
    return True


def analisar_broll(W, cid, rodar):
    """Analisador de b-roll da skill (fala × imagem, entrada na palavra, fim no corte, frame congelado). Devolve as linhas REPROVADO."""
    try:
        if not json.loads((W / "work" / cid / "plan.json").read_text(encoding="utf-8")).get("broll"):
            return ""
        prev = W / "saida" / "{}_rascunho.mp4".format(cid)
        rodar("Revisão do b-roll", ["scripts/analisar_broll.py", "work/{}/plan.json".format(cid)] + (["--video", "saida/{}_rascunho.mp4".format(cid)] if prev.exists() else []),
              ok=(0, 1), tempo=600)
        rel = (W / "work" / cid / "broll_relatorio.txt").read_text(encoding="utf-8")
        return "\n".join(l for l in rel.splitlines() if "REPROVADO" in l)[:1500]
    except Exception as e:
        log("analisador de b-roll do", cid, "não rodou:", e)
        return ""


def enquadrar_por_rosto(W, cid, plan, passo, trava=None, aplicar=True):
    """Mede o rosto em cada plano de câmera da prévia (rosto.py) e tira a pessoa da borda. Uma vez por corte."""
    prev = W / "saida" / "{}_rascunho.mp4".format(cid)
    pode = aplicar and (not trava or trava.livres is None or "enquadramento" in trava.areas)
    if not prev.exists() or not aplicar:
        return {}
    try:
        passo("Enquadramento pelo rosto")
        base = _base_do_corte(W, cid)
        r = subprocess.run([sys.executable, str(AQUI / "rosto.py"), str(plan), str(prev), "--transcript", str(W / "work" / cid / "transcript.json")]
                           + (["--base", str(base)] if base else []) + (["--aplicar"] if pode else []),
                           capture_output=True, text=True, timeout=900)
        res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except Exception as e:
        log("enquadramento pelo rosto do", cid, "não rodou:", e)
        return {}
    log("rosto do", cid, "(horizontal: {}, aplica: {}):".format(base.name if base else "nenhum", pode), json.dumps(res, ensure_ascii=False)[:600]
        if res else "sem resposta " + (r.stderr or "")[-300:])
    return {"refazer": bool(pode and (res.get("ajustes") or res.get("vazios")))}   # "sem_fala" fica só no log (falso positivo em prévia real)


FORA_QUADRO = """No corte {cid} (pasta {W}), QUEM ESTÁ FALANDO NÃO APARECE NA IMAGEM nestes trechos (o episódio editado mostra outra
pessoa reagindo; medido pela boca × voz por scripts falante.py): {lista}.
Trechos em que o falante aparece e fala (bons para abrir o corte): {falando}.
Regra do time: nunca deixar na tela a pessoa errada. Para cada trecho:
- no GANCHO (até {hook} s): o corte não pode abrir com quem não fala. Troque a abertura para uma frase forte de um trecho em que
  o falante aparece (refaça o gancho pelas ferramentas da skill, conferindo o transcript_diff) ou, se não houver frase boa, cubra o
  trecho inteiro com b-roll de vídeo.
- no CORPO: cubra o trecho INTEIRO com b-roll de VÍDEO ("broll" em plan.json, um ou mais inserts colados de 1,5–4 s cada, sem
  repetir arquivo, ligados ao que é dito); se o trecho for no FIM, passar de ~8 s e a ideia já tiver fechado antes dele, termine o
  corte antes dele (fim depois da última palavra que fecha a ideia).
Não mexa no resto do plano. {regras}
NÃO renderize nem rode gates. Responda APENAS com JSON: {{"ok": true, "notas": "o que fez em cada trecho"}}"""


def _sem_cobertura(fora, pl):
    """Partes dos trechos 'fora de quadro' que nenhum b-roll cobre."""
    cob = sorted((float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0)) for b in pl.get("broll") or [])
    resta = []
    for a, b in fora:
        t = a
        for c0, c1 in cob:
            if c1 <= t or c0 >= b:
                continue
            if c0 - t > 0.4:
                resta.append((round(t, 2), round(c0, 2)))
            t = max(t, c1)
        if b - t > 0.4:
            resta.append((round(t, 2), round(b, 2)))
    return resta


def pausas_do_corte(work):
    """Instantes de pausa entre palavras (≥ 0,08 s) do corte, em s na linha do tempo do corte."""
    try:
        ws = json.loads((Path(work) / "transcript.json").read_text(encoding="utf-8")).get("words") or []
        return [(float(a["end"]) + float(b["start"])) / 2 for a, b in zip(ws, ws[1:]) if float(b["start"]) - float(a["end"]) >= 0.08]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _na_pausa(t, pausas, folga=0.7):
    """A troca de pessoa no meio do plano cai na pausa entre palavras mais perto (Felipe, 09/11/2026: "antes da transição você
    troca a câmera pro host enquanto o convidado continua a falar"); sem pausa perto, fica onde a voz mediu."""
    perto = [x for x in pausas if abs(x - t) <= folga]
    return min(perto, key=lambda x: abs(x - t)) if perto else t


def _recorte_na_voz(pl, med, dur, pausas=()):
    """Plano aberto (2+ rostos): o recorte vai para o rosto de QUEM FALA (falante.medir_voz), dividindo o shot quando a fala troca
    de pessoa no meio (na pausa entre palavras). Devolve (shots mexidos, trechos [ini, fim] com close de quem NÃO está falando)."""
    import falante
    am = med.get("amostras") or []
    fora, mexeu = [], 0
    gancho = float((pl.get("hook") or {}).get("duration") or 0)   # no gancho não se empilha (RE: gancho_empilhado)
    for chave in ("shots", "_base_shots"):
        shots = sorted(pl.get(chave) or [], key=lambda s: float(s.get("start") or 0))
        if not shots:
            continue
        novos = []
        for i, sh in enumerate(shots):
            a = float(sh.get("start") or 0)
            b = float(shots[i + 1].get("start") or dur) if i + 1 < len(shots) else dur
            amo = [x for x in am if a <= x["t"] < b]
            abertos = [x for x in amo if len(x["rostos"]) >= 2]
            if not abertos or len(abertos) < 0.5 * len(amo):   # close: quem aparece está falando? (conta só no plano principal)
                if chave == "shots" and med.get("modo") == "voz":
                    for x in amo:
                        p = falante.quem_fala_em(med, x["t"] - 0.25, x["t"] + 0.25)
                        if len(x["rostos"]) == 1 and p is not None and x["rostos"][0][2] != p:
                            if fora and x["t"] - fora[-1][1] <= 0.6:
                                fora[-1][1] = x["t"] + 0.5
                            else:
                                fora.append([x["t"], x["t"] + 0.5])
                novos.append(sh)
                continue
            partes = []   # trechos do shot por pessoa que fala
            for fa, fb, p in med.get("falas") or []:
                ia, ib = max(a, fa), min(b, fb)
                if ib - ia <= 0:
                    continue
                if partes and partes[-1][2] == p:
                    partes[-1][1] = ib
                else:
                    partes.append([ia, ib, p])
            minimo = FALA_HOST_MIN if med.get("por_frase") else falante.VOZ_MIN   # por frase a voz é firme: interjeição de 1 s conta (RE §5)
            partes = [x for x in partes if x[1] - x[0] >= minimo] or partes[:1]
            if not partes:
                novos.append(sh)
                continue
            partes[0][0] = a
            for x in partes[1:]:
                x[0] = min(max(_na_pausa(x[0], pausas), a + 0.5), b - 0.5)
            for j, (pa, pb, p) in enumerate(partes):
                cxs = sorted(r[0] for x in abertos if pa <= x["t"] < pb for r in x["rostos"] if r[2] == p) \
                    or sorted(r[0] for x in abertos for r in x["rostos"] if r[2] == p)
                novo = dict(sh) if j == 0 else {k: v for k, v in sh.items() if k not in ("punch", "on_word")}
                novo["start"] = round(pa, 3)
                membros = (med.get("grupos") or {}).get(str(p))
                if membros and pa >= gancho:   # fala dos convidados (a voz dos dois não se separa): a dupla empilhada
                    pos = []
                    for m in membros:
                        q = sorted((r[0], r[1]) for x in abertos if pa <= x["t"] < pb for r in x["rostos"] if r[2] == m)
                        if q:
                            pos.append(q[len(q) // 2])
                    if len(pos) >= 2:
                        pos = sorted(pos[:2])
                        stack = [{"cx": round(cx, 3), "cy": round(cy, 3)} for cx, cy in pos]
                        if novo.get("stack") != stack:
                            novo["stack"] = stack
                            mexeu += 1
                        novos.append(novo)
                        continue
                if cxs:
                    cx = round(cxs[len(cxs) // 2], 3)
                    if novo.get("stack") or abs(float(novo.get("cx") or 0.5) - cx) > 0.06:
                        novo.pop("stack", None)
                        novo["cx"] = cx
                        mexeu += 1
                novos.append(novo)
        pl[chave] = novos
    return mexeu, [[round(x, 2), round(y, 2)] for x, y in fora if y - x >= 1.5]


def _cobrir_fora(W, cid, pl, resta, falando, passo, higgs, lote_id):
    vazios = decisoes_editor(W / "work" / cid).get("sem_visual") or []
    resta = [(a, b) for a, b in resta if not _cruza(vazios, a, b)]   # o editor tirou a imagem dali: a escolha é dele
    if not resta:
        return
    hook = float((pl.get("hook") or {}).get("duration") or 0)
    try:
        claude(FORA_QUADRO.format(cid=cid, W=W, lista=", ".join("{}–{} s".format(a, b) for a, b in resta), hook=round(hook, 1),
                                  falando=", ".join("{}–{} s".format(a, b) for a, b in falando) or "nenhum",
                                  regras=REGRAS_BROLL.format(pexels=_pexels(), bib=BIBLIOTECA_CW, proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum")),
               W, "sonnet", ao_passo=passo, limite=1800, higgs=higgs, higgs_lote=lote_id)
    except Exception as e:
        log("quem fala do", cid, ": correção falhou:", e)


def _base_do_corte(W, cid):
    """Vídeo horizontal do corte (trechos do bruto juntos) para medir quem fala. O base.mov do render só sai na etapa de motion,
    depois do render final: nos cortes novos o "quem fala" não rodava ("sem base.mov", lote 19 inteiro em 03/11/2026).
    Usa o base.mov se ele for mais novo que o transcript; senão monta base_quem_fala.mov com o mesmo stage_base do render."""
    work = W / "work" / cid
    tr = work / "transcript.json"
    for b in (work / "base.mov", work / "base_quem_fala.mov"):
        if b.exists() and tr.exists() and b.stat().st_mtime >= tr.stat().st_mtime:
            return b
    bruto = next(W.parent.glob("bruto.*"), None)
    if not bruto or not tr.exists():
        return None
    destino = work / "base_quem_fala.mov"
    cod = ("import json, sys, tempfile, shutil; from pathlib import Path; sys.path.insert(0, 'scripts'); import render\n"
           "rg = [(float(a), float(b)) for a, b in json.load(open(sys.argv[2]))['ranges']]\n"
           "d = Path(tempfile.mkdtemp()); out = render.stage_base(sys.argv[1], rg, d / 'b.mp4', True, d)\n"
           "shutil.move(str(out), sys.argv[3]); shutil.rmtree(d, ignore_errors=True)")
    try:
        r = subprocess.run([sys.executable, "-c", cod, str(bruto), str(tr), str(destino)], cwd=str(W), capture_output=True, text=True, timeout=1200)
        if r.returncode or not destino.exists():
            log("quem fala do", cid, ": não montou o vídeo horizontal:", (r.stderr or r.stdout)[-200:])
            return None
    except Exception as e:
        log("quem fala do", cid, ": não montou o vídeo horizontal:", e)
        return None
    return destino


def _recorte_pela_boca(pl, med, rid, dur, lados=None, voz_ok=False):
    """Em TODO plano de câmera com 2+ rostos o recorte fica em quem fala (Felipe, 06/11/2026: na troca de câmera o corte ficava
    entre as duas pessoas ou com as duas separadas). Ordem: 1) o lado pedido pelo editor no ajuste (lados_pedidos), sem passar
    pelo detector; 2) a boca × voz (falante.medir v2, plano inteiro e janela a janela); 3) continuidade: quem falava no plano
    ANTERIOR (identidade do rosto pelo SFace). Sem nada disso NÃO chuta (09/11/2026: o "plano seguinte" e o "rosto maior" punham
    a pessoa errada na abertura do l31c02): o trecho fica como está e entra em "duvidas" (aviso na prévia), a não ser que a voz
    já tenha decidido (voz_ok). Divide o shot na troca de câmera e quando a fala passa para a outra pessoa (≥ 2 s).
    Devolve {"mexeu", "duvidas": [[ini, fim]], "impostos": [[ini, fim, lado]]}."""
    import falante
    planos = med.get("planos") or []

    def ident(p, r):
        labs = [l for t, cx, cy, l in rid if p["ini"] <= t < p["fim"] and abs(cx - r["cx"]) < 0.08]
        return max(set(labs), key=labs.count) if labs else None

    def quem(p):   # índice do rosto que fala no plano todo, ou None
        if voz_ok:   # a voz (mapa do episódio ou do corte) já pôs o recorte: a boca, fraca no plano aberto, não desfaz (09/11/2026)
            return None
        rs = p.get("rostos") or []
        if p.get("falante") is not None:
            return p["falante"]
        med_ = [j for j, r in enumerate(rs) if r.get("sync") is not None]
        if med_:
            k = max(med_, key=lambda j: rs[j]["sync"])
            if rs[k]["sync"] >= 0.2 and (len(med_) == 1 or rs[k]["sync"] - max(rs[j]["sync"] for j in med_ if j != k) >= 0.1):
                return k
        return None

    certo = []   # identidade de quem fala, por plano (None se não se sabe)
    for p in planos:
        k = quem(p)
        rs = p.get("rostos") or []
        if k is None and len(rs) == 1 and p.get("estado") != "fora_de_quadro":
            k = 0   # close de uma pessoa só, sem sinal de que ela só ouve
        certo.append(ident(p, rs[k]) if k is not None else None)
    decis, duvidas, impostos = [], [], []   # decis: (ini, fim, cx)
    for n, p in enumerate(planos):
        rs = p.get("rostos") or []
        if len(rs) < 2:
            continue
        k = quem(p)
        if k is None and not voz_ok:   # continuidade: quem falava antes da troca de câmera
            alvo = next((certo[m] for m in range(n - 1, -1, -1) if certo[m] is not None), None)
            k = next((j for j, r in enumerate(rs) if alvo is not None and ident(p, r) == alvo), None)
        # quem fala janela a janela (a fala pode passar para a outra pessoa sem troca de câmera)
        jan = {}
        for j, r in enumerate([] if voz_ok else rs):
            for t, sy in r.get("serie") or []:
                if sy is not None and sy >= 0.30 and (t not in jan or sy > jan[t][1]):
                    jan[t] = (j, sy)
        seq = sorted((t, j) for t, (j, _) in jan.items())
        trechos, atual, i = [[p["ini"], k]], k, 0
        while i < len(seq):
            t, j = seq[i]
            m = i
            while m < len(seq) and seq[m][1] == j:
                m += 1
            if j != atual and m - i >= 2:
                tt = max(p["ini"], t - 0.5)
                if atual is None and tt < p["ini"] + 1.0:
                    trechos[-1][1] = atual = j   # sem decisão no começo do plano: a boca decide desde o início
                elif p["ini"] + 1.0 <= tt <= p["fim"] - 1.0:
                    trechos.append([tt, j])
                    atual = j
            i = m
        segs = [(ta, trechos[q + 1][0] if q + 1 < len(trechos) else p["fim"], None if j is None else rs[j]["cx"])
                for q, (ta, j) in enumerate(trechos)]
        for a, b, lado in falante.trechos_do_lado(lados, p["ini"], p["fim"]):
            kl = falante.rosto_do_lado([r["cx"] for r in rs], lado)
            if kl is not None:
                segs = _sobrepor(segs, a, b, rs[kl]["cx"])
                impostos.append([round(a, 2), round(b, 2), lado])
                if b >= p["fim"] - 0.05:
                    atual = kl
        for a, b, cx in segs:
            if cx is not None:
                decis.append((a, b, cx))
            elif not voz_ok and b - a >= 0.5:
                if duvidas and a - duvidas[-1][1] <= 0.1:
                    duvidas[-1][1] = round(b, 2)
                else:
                    duvidas.append([round(a, 2), round(b, 2)])
        if atual is not None:
            certo[n] = ident(p, rs[atual]) or certo[n]
    res = {"mexeu": _aplicar_recortes(pl, decis, dur), "duvidas": duvidas, "impostos": impostos}
    return res


def _aplicar_recortes(pl, decis, dur):
    """Põe o cx de cada decisão (ini, fim, cx) nos shots do plano, dividindo o shot nas bordas da decisão. Devolve quantos mudaram."""
    mexeu = 0
    if not decis:
        return 0
    for chave in ("shots", "_base_shots"):
        shots = sorted(pl.get(chave) or [], key=lambda s: float(s.get("start") or 0))
        if not shots:
            continue
        pontos = sorted({round(float(s.get("start") or 0), 3) for s in shots} |
                        {round(x, 3) for a, b, _ in decis for x in (a, b) if 0 < x < dur})
        novos = []
        for i, x in enumerate(pontos):
            y = pontos[i + 1] if i + 1 < len(pontos) else dur
            if y - x <= 0.04:
                continue
            sh = [s for s in shots if float(s.get("start") or 0) <= x + 0.001]
            sh = sh[-1] if sh else shots[0]
            d = next((d for d in decis if d[0] <= (x + y) / 2 < d[1]), None)
            proprio = abs(float(sh.get("start") or 0) - x) < 0.002
            novo = dict(sh) if proprio else {k: v for k, v in sh.items() if k not in ("punch", "on_word")}
            novo["start"] = x
            if d is not None and (novo.get("stack") or abs(float(novo.get("cx") or 0.5) - d[2]) > 0.06):
                novo.pop("stack", None)
                novo["cx"] = round(d[2], 3)
                mexeu += chave == "shots"
            ant = novos[-1] if novos else None
            if ant is not None and not proprio and ant.get("cx") == novo.get("cx") and bool(ant.get("stack")) == bool(novo.get("stack")) \
                    and ant.get("camera") == novo.get("camera"):
                continue   # mesmo enquadramento: não divide à toa
            novos.append(novo)
        pl[chave] = novos
    return mexeu


def guardar_enquadramento(W, cid, duvidas=None, impostos=None):
    """work/<cid>/enquadramento.json: trechos de plano aberto sem decisão de quem fala (vão como aviso na prévia) e os que
    seguiram o lado pedido pelo editor (vão para a conferência do ajuste)."""
    arq = W / "work" / cid / "enquadramento.json"
    if not duvidas and not impostos:
        arq.unlink(missing_ok=True)
        return
    arq.write_text(json.dumps({"duvidas": duvidas or [], "impostos": impostos or []}, ensure_ascii=False), encoding="utf-8")


def aviso_enquadramento(work):
    """Texto do aviso da prévia (e da conferência) a partir de work/<cid>/enquadramento.json."""
    try:
        e = json.loads((Path(work) / "enquadramento.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    seg = lambda a, b: ("o corte todo" if a is None else "{:.0f} s".format(a) if b is None or b <= a
                        else "{:.0f}–{:.0f} s".format(a, b))
    duv = ("enquadramento em dúvida em " + ", ".join(seg(a, b) for a, b in e.get("duvidas") or [])
           + " (plano aberto sem sinal claro de quem fala; se estiver errado, peça o ajuste dizendo o lado: esquerda/direita)"
           if e.get("duvidas") else "")
    imp = ("recorte na pessoa pedida pelo editor em " + ", ".join("{} ({})".format(seg(a, b), l) for a, b, l in e.get("impostos") or [])
           if e.get("impostos") else "")
    if e.get("errada"):   # medido no vídeo que saiu (voz × rosto pelo mapa do episódio)
        duv = "; ".join(x for x in [duv, "pessoa errada na tela em " + ", ".join(seg(a, b) for a, b in e["errada"])
                                                      + " (quem aparece não é quem fala; peça o ajuste se incomodar)"] if x)
    return duv, imp


def mapa_do_episodio(pasta_ep):
    """Caminho do mapa de quem é quem no episódio (falante.mapa_episodio), calculado uma vez por episódio (o primeiro operário
    calcula, os outros esperam a trava). None se o episódio não tem mapa confiável (uma pessoa só, vozes que não separam)."""
    import fcntl
    pasta_ep = Path(pasta_ep)
    arq = pasta_ep / "mapa_falantes.json"
    bruto = next((b for b in pasta_ep.glob("bruto.*") if b.suffix != ".parcial"), None)
    try:   # mapa da regra antiga (voz só de quem tem close sozinho): refaz uma vez (12/11/2026)
        velho = json.loads(arq.read_text(encoding="utf-8")) if arq.exists() else {}
        if velho.get("ok") and velho.get("versao") != 2:   # o que falhou não é refeito a cada corte (custa ~1 h)
            arq.unlink()
    except (OSError, ValueError):
        arq.unlink(missing_ok=True)
    if not arq.exists() and bruto:
        with open(pasta_ep / ".mapa_falantes.lock", "w") as trava_:
            fcntl.flock(trava_, fcntl.LOCK_EX)
            if not arq.exists():
                try:
                    r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(bruto), "--criar-mapa", "--mapa", str(arq)],
                                       capture_output=True, text=True, timeout=3600)
                    log("mapa de quem é quem do episódio", pasta_ep.name, ":", (r.stdout.strip().splitlines() or [r.stderr[-300:]])[-1][:400])
                except Exception as e:
                    log("mapa do episódio", pasta_ep.name, "não saiu:", e)
                    arq.write_text(json.dumps({"ok": False, "motivo": str(e)[:200]}), encoding="utf-8")
    try:
        ok = json.loads(arq.read_text(encoding="utf-8")).get("ok")
    except (OSError, ValueError):
        return None
    if ok and bruto and not (pasta_ep / ".rostos_enviados").exists():   # (1.84.0) a Central mostra o rosto de cada pessoa
        (pasta_ep / ".rostos_enviados").touch()
        threading.Thread(target=enviar_rostos, args=(pasta_ep, arq, bruto), daemon=True).start()
    return arq if ok else None


def enviar_rostos(pasta_ep, arq_mapa, bruto, n=48):
    """Um recorte pequeno do rosto de cada pessoa do mapa (o maior rosto achado em ~48 quadros do episódio), para o time
    confirmar quem é host e quem é convidado na Central. Só a imagem vai; a ficha (vetor do rosto e da voz) fica no servidor."""
    import base64
    import cv2
    import numpy as np
    try:
        pessoas = [p for p in json.loads(Path(arq_mapa).read_text(encoding="utf-8")).get("pessoas") or [] if any(p.get("rosto") or [])]
        dur = ffprobe_dur(bruto) or 0
        if not pessoas or dur < 10:
            return
        R = np.array([p["rosto"] for p in pessoas], float)
        R /= np.linalg.norm(R, axis=1, keepdims=True) + 1e-9
        yn = sf = None
        melhor = {}
        for k in range(n):
            t = dur * (k + 0.5) / n
            r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "{:.2f}".format(t), "-i", str(bruto), "-frames:v", "1", "-vf", "scale=1280:-2",
                                "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, timeout=120)
            im = cv2.imdecode(np.frombuffer(r.stdout, np.uint8), cv2.IMREAD_COLOR) if r.stdout else None
            if im is None:
                continue
            h_, w_ = im.shape[:2]
            if yn is None:
                yn = cv2.FaceDetectorYN.create(str(AQUI / "face_detection_yunet.onnx"), "", (w_, h_), 0.7, 0.3, 5000)
                sf = cv2.FaceRecognizerSF.create(str(AQUI / "face_recognition_sface.onnx"), "")
            yn.setInputSize((w_, h_))
            _, fs = yn.detect(im)
            for f in fs if fs is not None else []:
                if f[2] < w_ * 0.03:
                    continue
                e = sf.feature(sf.alignCrop(im, f)).flatten()
                sims = R @ (e / (np.linalg.norm(e) + 1e-9))
                j = int(sims.argmax())
                if sims[j] < 0.35 or f[2] <= melhor.get(j, (0,))[0]:   # um quadro contra o centro do grupo do mapa: 0,35 basta (a pessoa certa é a mais perto)
                    continue
                x, y, w, hh = [int(v) for v in f[:4]]
                m = int(max(w, hh) * 0.45)
                crop = im[max(0, y - m):min(h_, y + hh + m), max(0, x - m):min(w_, x + w + m)]
                if crop.size:
                    melhor[j] = (f[2], cv2.resize(crop, (160, int(160 * crop.shape[0] / crop.shape[1]))))
        saida = []
        for j, (_, crop) in sorted(melhor.items()):
            ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if ok:
                saida.append({"id": pessoas[j]["id"], "cx": pessoas[j].get("cx"), "img": "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()})
        if saida:
            srv("rostos", episodio=int(Path(pasta_ep).name), pessoas=saida)
            log("quem é quem do episódio", Path(pasta_ep).name, ":", len(saida), "rosto(s) na Central para confirmar")
    except Exception as e:
        log("rostos do episódio", Path(pasta_ep).name, "não foram:", e)


def papeis_confirmados(mapa):
    """(1.84.0) {pessoa: "host"|"convidado"} que o time confirmou na Central para o episódio do mapa; {} se ninguém confirmou."""
    try:
        d = srv("papeis", episodio=int(Path(mapa).parent.name)) or {}
    except Exception:
        return {}
    pap = {int(k): (v or {}).get("papel") for k, v in d.items() if str(k).isdigit() and (v or {}).get("papel") in ("host", "convidado")}
    return pap if len(set(pap.values())) == 2 else {}


FALA_HOST_MIN = 0.8   # fala (frase decidida pela voz) mais curta que isso não move o recorte; a regra vigente pede o host na
                      # tela mesmo numa interjeição de 1 s ("Usou um hack.", EP36_c1)
ERRADA_TRAVA = 0.25   # pessoa errada na tela em mais que isso do corte: não vai para a prévia (Felipe, 09/11/2026)
# FAIL dos gates que o time vê como corte com defeito (lote 79: legenda adiantada/atrasada/parada sobre silêncio). Os outros
# (respiração na emenda, trecho parado, loudness, enquadramento) reprovam quase todo corte e seguem só no gates.json.
QC_GRAVE = re.compile(r"Legenda ANTES da fala|Legenda SEM FALA|Legenda ATRASADA|Voz SEM LEGENDA|Corte brusco|Emenda com VOZ dos dois lados")
QC_LEGENDA = re.compile(r"Legenda|Voz SEM LEGENDA")


def pessoa_errada(video, mapa, frases=None):
    """Mede NO VÍDEO QUE SAIU (vertical) os trechos com uma pessoa conhecida na tela enquanto OUTRA fala (voz e rosto contra o
    mapa do episódio). Devolve (fração do corte, [[ini, fim]]) ou None se não deu para medir."""
    import falante
    try:
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(video), "--voz", "--mapa", str(mapa), "--confia-mapa"]
                           + (["--frases", str(frases)] if frases else []), capture_output=True, text=True, timeout=1500)
        med = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except Exception as e:
        log("conferência de quem aparece não rodou:", e)
        return None
    if med.get("modo") != "mapa":
        return None
    trechos = []
    for x in med.get("amostras") or []:
        rs = [r_ for r_ in x["rostos"] if r_[2] >= 0]
        quem = falante.quem_fala_em(med, x["t"] - 0.25, x["t"] + 0.25)
        do_grupo = rs and rs[0][2] in ((med.get("grupos") or {}).get(str(quem)) or [])   # um dos convidados na tela com a voz deles
        if len(rs) == 1 and quem is not None and rs[0][2] != quem and not do_grupo:
            if trechos and x["t"] - trechos[-1][1] <= 0.6:
                trechos[-1][1] = x["t"] + 0.5
            else:
                trechos.append([x["t"], x["t"] + 0.5])
    trechos = [[round(a, 1), round(b, 1)] for a, b in trechos if b - a >= 1.0]   # um quadro solto não conta
    dur = ffprobe_dur(video) or 0
    return (sum(b - a for a, b in trechos) / dur if dur else 0.0), trechos


def mesma_linha_do_tempo(video, work):
    """O vídeo final tem a duração do corte (transcript)? Só então o segundo medido nele é o mesmo segundo do plano."""
    try:
        d = float(json.loads((Path(work) / "transcript.json").read_text(encoding="utf-8")).get("duration") or 0)
    except (OSError, ValueError, TypeError):
        return False
    return bool(d) and abs((ffprobe_dur(video) or 0) - d) <= 1.0


def corrigir_pessoa_errada(W, cid, plan, trechos, mapa, passo, higgs, lote_id, estilo, centrar=False):
    """A pessoa errada MEDIDA no vídeo que saiu é corrigida antes da prévia, não só avisada (Felipe, 11/11/2026: l46c02 e l46c03
    abriram com quem ouve). No vídeo horizontal: se quem fala está na imagem no trecho, o recorte vai nele; se não está (close de
    quem ouve), o trecho é coberto com b-roll. Devolve True se mudou o plano (precisa renderizar de novo)."""
    import falante
    base = _base_do_corte(W, cid)
    if not base or not plan.exists():
        return False
    try:
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base), "--voz", "--mapa", str(mapa), "--confia-mapa",
                            "--frases", str(W / "work" / cid / "transcript.json")], capture_output=True, text=True, timeout=1500)
        med = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except Exception as e:
        log("pessoa errada do", cid, ": medida no horizontal não rodou:", e)
        return False
    if med.get("modo") != "mapa":
        return False
    dur = ffprobe_dur(base) or 0
    pausas = pausas_do_corte(W / "work" / cid)
    decis, resta = [], []
    for a, b in trechos:
        amo = [x for x in med.get("amostras") or [] if a - 0.5 <= x["t"] < b + 0.5]
        cxs = []
        for x in amo:
            p = falante.quem_fala_em(med, x["t"] - 0.25, x["t"] + 0.25)
            cxs += [r_[0] for r_ in x["rostos"] if p is not None and r_[2] == p]
        if amo and len(cxs) >= 0.5 * len(amo):   # quem fala está no plano aberto: só mover o recorte
            ini = 0.0 if a <= 1.0 else max(0.0, _na_pausa(a - 0.3, pausas))
            decis.append((ini, min(dur, _na_pausa(b + 0.3, pausas)), sorted(cxs)[len(cxs) // 2]))
        else:
            resta.append((a, b))
    pl = json.loads(plan.read_text(encoding="utf-8"))
    mexeu = _aplicar_recortes(pl, decis, dur)
    if mexeu:
        plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
    log("pessoa errada do", cid, ": recorte movido para quem fala em", mexeu, "trecho(s)", decis or "", "· sem quem fala na imagem em", resta or "nenhum")
    resta = _sem_cobertura(resta, pl)
    if resta and not formato_canal2(estilo):
        _cobrir_fora(W, cid, pl, resta, [[x, y] for x, y, _ in med.get("falas") or []], passo, higgs, lote_id)
    if mexeu and centrar:
        centralizar(W, cid, plan, base, passo)
    (W / "work" / cid / "base_quem_fala.mov").unlink(missing_ok=True)
    return bool(mexeu or resta)


def enquadramento_novo(lote, estilo):
    """Chave antigo/novo do enquadramento (12/11/2026). Novo = centro pelos ombros medido em cada plano (centro.py). Só no Titeu
    (Zeca, Breu e Nanquim têm enquadramento próprio). Volta ao antigo com CW_ENQUADRAMENTO=antigo no servidor ou, num lote só,
    escrevendo "enquadramento antigo" nas instruções do lote."""
    if formato_canal2(estilo) or formato_dark(estilo) or formato_nanquim(estilo):
        return False
    if re.search(r"enquadramento\s+(antigo|velho)", (lote or {}).get("instrucoes") or "", re.I):
        return False
    return os.environ.get("CW_ENQUADRAMENTO", "novo").strip().lower() != "antigo"


def centralizar(W, cid, plan, base, passo):
    """Enquadramento novo: o cx de cada plano vai para o meio dos ombros de quem já está no recorte (centro.py, no vídeo horizontal)."""
    passo("Centralizando pelos ombros")
    try:
        r = subprocess.run([sys.executable, str(AQUI / "centro.py"), str(plan), str(base), "--aplicar"], capture_output=True, text=True, timeout=900)
        res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {"ok": False, "motivo": (r.stderr or "sem saída")[-200:]}
    except Exception as e:
        log("centro do", cid, "não rodou:", e)
        return 0
    if not res.get("ok"):
        log("centro do", cid, "não rodou:", res.get("motivo"))
        return 0
    aj = res.get("ajustes") or []
    log("centro do", cid, ": {} plano(s) centralizado(s) pelos ombros".format(len(aj)),
        ", ".join("{}–{} s {}→{}".format(x["ini"], x["fim"], x["cx_antes"], x["cx_novo"]) for x in aj)[:500],
        "· sem medida em", res.get("sem_medida") or "nenhum", "· {} s".format(res.get("tempo_s")))
    return len(aj)


def pedidos_impostos(work):
    """Trechos em que o recorte seguiu o pedido do editor (lado ou papel): a medida automática não desfaz nem acusa."""
    try:
        return [(float(a), float(b)) for a, b, *_ in json.loads((Path(work) / "enquadramento.json").read_text(encoding="utf-8")).get("impostos") or []]
    except (OSError, ValueError, TypeError):
        return []


def _sem_os_pedidos(pe, work):
    """Tira da "pessoa errada" medida os trechos em que o editor disse quem aparece (a decisão dele vale acima da medida)."""
    imp = pedidos_impostos(work)
    if not pe or not pe[1] or not imp:
        return pe
    frac, trechos = pe
    fica = [t for t in trechos if not _cruza(imp, t[0], t[1])]
    tot = sum(b - a for a, b in trechos)
    return (frac * sum(b - a for a, b in fica) / tot if tot else 0.0), fica


def pessoa_pedida(W, cid, plan, pedidos, mapa, passo, trava, higgs, lote_id, centrar=False):
    """O editor pediu o host/convidado na tela (papeis_pedidos): o recorte vai nessa pessoa, reconhecida pelo rosto no mapa do
    episódio, no trecho pedido; sem tempo no pedido, onde ela fala e outra aparece. Sem papéis conhecidos (episódio sem outro
    mapa), o pedido com tempo vira "a outra pessoa" (a que não estava no recorte). Onde a pessoa pedida não está na imagem, o
    trecho é coberto com b-roll (regra do time: nunca a pessoa errada na tela). Devolve o texto do que não deu para fazer."""
    import falante
    base = _base_do_corte(W, cid)
    if not base or not plan.exists():
        return "sem o vídeo horizontal do corte"
    passo("Pondo na tela quem o editor pediu")
    try:
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base), "--voz", "--mapa", str(mapa), "--confia-mapa",
                            "--frases", str(W / "work" / cid / "transcript.json")], capture_output=True, text=True, timeout=1500)
        med = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except Exception as e:
        log("pessoa pedida do", cid, "não rodou:", e)
        return "a medida de quem aparece não rodou"
    if med.get("modo") != "mapa":
        return "o episódio não tem o mapa de quem é quem"
    papeis = papeis_do_mapa(mapa)
    dur = ffprobe_dur(base) or 0
    pl = json.loads(plan.read_text(encoding="utf-8"))
    amostras = sorted(med.get("amostras") or [], key=lambda x: x["t"])
    meio = (amostras[1]["t"] - amostras[0]["t"]) / 2 if len(amostras) > 1 else 0.25
    shots = sorted(pl.get("shots") or [], key=lambda s: float(s.get("start") or 0))
    cortes = sorted({float(s.get("start") or 0) for s in pl.get("_base_shots") or shots})
    pausas = pausas_do_corte(W / "work" / cid)

    def no_recorte(x):   # quem está no recorte na amostra x (o rosto mais perto do cx do shot); None em tela dividida
        sh = [s for s in shots if float(s.get("start") or 0) <= x["t"] + 0.01]
        if not sh or sh[-1].get("stack"):
            return None
        cx = float(sh[-1].get("cx") or 0.5)
        rs = [r_ for r_ in x["rostos"] if r_[2] >= 0 and abs(r_[0] - cx) <= 0.158]
        return min(rs, key=lambda r_: abs(r_[0] - cx))[2] if rs else None

    def ajeita(t):   # borda na troca de câmera mais perto (até 0,5 s), senão na pausa entre palavras
        perto = [c_ for c_ in cortes if abs(c_ - t) <= 0.5]
        return min(perto, key=lambda c_: abs(c_ - t)) if perto else _na_pausa(t, pausas)

    decis, resta, impostos, nao_deu = [], [], [], []
    for ped in pedidos:
        alvos_papel = {p for p, r_ in papeis.items() if r_ == ped["papel"]}
        if ped["t0"] is None:
            if not papeis:
                nao_deu.append("não sei quem é o {} neste episódio (sem outro episódio para comparar o rosto); diga o lado (esquerda/direita)".format(ped["papel"]))
                continue
            janelas = [(a, b) for a, b, p in med.get("falas") or [] if p in alvos_papel and b - a >= FALA_HOST_MIN]
        else:
            a = dur + ped["t0"] if ped["t0"] < 0 else ped["t0"]
            janelas = [(max(0.0, a), dur if ped["t1"] is None else min(dur, ped["t1"]))]
        for a, b in janelas:
            amo = [x for x in amostras if a <= x["t"] < b]
            if not amo:
                continue
            mostrados = [no_recorte(x) for x in amo]
            if papeis:
                alvos = alvos_papel
            else:   # sem papéis: "a outra pessoa", a que estava no recorte é a errada
                conh = [m for m in mostrados if m is not None]
                errado = max(set(conh), key=conh.count) if conh else None
                alvos = {r_[2] for x in amo for r_ in x["rostos"] if r_[2] >= 0 and r_[2] != errado}
            if ped["t0"] is None and all(m in alvos for m in mostrados if m is not None):
                continue   # pedido sem tempo: onde a pessoa pedida já está na tela, nada a fazer
            falando = falante.quem_fala_em(med, a, b)
            vis = [r_[2] for x in amo for r_ in x["rostos"] if r_[2] in alvos]
            alvo = falando if falando in alvos else (max(set(vis), key=vis.count) if vis else None)
            if ped["t0"] is not None and b < dur - 0.5:   # "no começo": vai até a pessoa pedida acabar a fala (no máximo +6 s)
                b = max([b] + [min(fb, b + 6.0) for fa, fb, fp in med.get("falas") or [] if fp == alvo and fa < b <= fb])
                b = min(dur, _na_pausa(b, pausas))
                amo = [x for x in amostras if a <= x["t"] < b]
            segs = []   # [ini, fim, [cx]] com cx vazio = a pessoa pedida não está na imagem
            for x in amo:
                c_ = next((r_[0] for r_ in x["rostos"] if r_[2] == alvo), None) if alvo is not None else None
                if segs and (not segs[-1][2]) == (c_ is None) and (c_ is None or abs(segs[-1][2][-1] - c_) < 0.06):
                    segs[-1][1] = x["t"] + meio
                    if c_ is not None:
                        segs[-1][2].append(c_)
                else:
                    segs.append([x["t"] - meio, x["t"] + meio, [] if c_ is None else [c_]])
            segs[0][0], segs[-1][1] = a, b
            for k in range(1, len(segs)):
                segs[k][0] = segs[k - 1][1] = ajeita(segs[k][0])
            for x0, x1, cxs in segs:
                x0, x1 = (0.0 if x0 <= 1.0 else max(0.0, x0)), (dur if x1 >= dur - 0.5 else min(dur, x1))
                if x1 - x0 < 0.6:
                    continue
                if cxs:
                    decis.append((x0, x1, sorted(cxs)[len(cxs) // 2]))
                    impostos.append([round(x0, 2), round(x1, 2), ped["papel"]])
                else:
                    resta.append((round(x0, 2), round(x1, 2)))
                    impostos.append([round(x0, 2), round(x1, 2), ped["papel"] + " fora da imagem, coberto com b-roll"])
    mexeu = _aplicar_recortes(pl, decis, dur)
    if mexeu:
        plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
    resta = _sem_cobertura(resta, pl)
    if resta:
        if trava is not None and "broll" not in trava.areas:   # cobrir é o jeito de cumprir "não é o convidado" sem o host na imagem
            trava.areas.add("broll")
            trava.livres = chaves_livres(trava.areas)
        _cobrir_fora(W, cid, pl, resta, [[x, y] for x, y, _ in med.get("falas") or []], passo, higgs, lote_id)
    if centrar and mexeu:
        centralizar(W, cid, plan, base, passo)
    if impostos:
        arq = W / "work" / cid / "enquadramento.json"
        try:
            e = json.loads(arq.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            e = {}
        e["impostos"] = (e.get("impostos") or []) + impostos
        arq.write_text(json.dumps(e, ensure_ascii=False), encoding="utf-8")
    log("pessoa pedida do", cid, ": papéis", papeis or "desconhecidos", "· recorte imposto em", impostos or "nenhum", "· coberto em", resta or "nenhum",
        "· não deu:", "; ".join(nao_deu) or "nada")
    (W / "work" / cid / "base_quem_fala.mov").unlink(missing_ok=True)
    return "; ".join(nao_deu)


def enquadrar_quem_fala(W, cid, plan, passo, trava, negados=()):
    """Passo final do enquadramento de TODOS os agentes de corte: cada troca de câmera é conferida pela boca de quem fala,
    e o lado pedido pelo editor no ajuste ("quem fala é a pessoa à direita") manda sobre o detector."""
    if trava and trava.livres is not None and "enquadramento" not in trava.areas:
        return
    base = _base_do_corte(W, cid)
    if not base or not plan.exists():
        return
    lados = (lados_pedidos(trava.itens) if trava else []) + list(negados)
    try:
        voz_ok = json.loads((W / "work" / cid / "quem_fala.json").read_text(encoding="utf-8")).get("modo") in ("voz", "mapa")
    except (OSError, ValueError):
        voz_ok = False
    passo("Enquadramento em quem fala (boca, a cada troca de câmera)")
    try:
        import falante
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base)], capture_output=True, text=True, timeout=900)
        med = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
        if not any(len(p.get("rostos") or []) >= 2 for p in med.get("planos") or []):
            guardar_enquadramento(W, cid)
            if lados:
                log("enquadramento do", cid, ": lado pedido", lados, "mas nenhum plano aberto (só closes): reenquadrar não resolve")
            return   # nenhum plano aberto: nada a decidir
        rid, _ = falante.rostos_id(base)
        pl = json.loads(plan.read_text(encoding="utf-8"))
        res = _recorte_pela_boca(pl, med, rid, ffprobe_dur(base) or 0, lados, voz_ok)
        if res["mexeu"]:
            plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        guardar_enquadramento(W, cid, res["duvidas"], res["impostos"])
        log("enquadramento do", cid, ": recorte em quem fala (boca) em", res["mexeu"], "trecho(s) de plano aberto",
            "· lado pedido em {}".format(res["impostos"]) if res["impostos"] else "",
            "· em dúvida em {}".format(res["duvidas"]) if res["duvidas"] else "")
    except Exception as e:
        log("enquadramento do", cid, "pela boca não rodou:", e)


def quem_fala(W, cid, plan, passo, trava, estilo, higgs, lote_id, centrar=False):
    try:
        try:   # o lado da versão ENTREGUE (a trava fotografa antes do Claude do ajuste mexer): é dele que o editor reclamou
            negados = lados_negados(trava.itens, (getattr(trava, "antes", None) or {}).get("plan.json")) if trava else []
        except (OSError, ValueError, TypeError, AttributeError):
            negados = []
        if negados:
            log("quem fala do", cid, ": o editor disse que não é essa pessoa; recorte na pessoa do outro lado em", negados)
        r = _quem_fala(W, cid, plan, passo, trava, estilo, higgs, lote_id)
        enquadrar_quem_fala(W, cid, plan, passo, trava, negados)
        base = _base_do_corte(W, cid) if centrar and (not trava or trava.livres is None or "enquadramento" in trava.areas) else None
        if base:   # enquadramento novo: depois de decidir QUEM fica no recorte, centraliza pelos ombros
            centralizar(W, cid, plan, base, passo)
        return r
    finally:   # o vídeo montado só para medir tem ~1 GB: não fica no disco
        (W / "work" / cid / "base_quem_fala.mov").unlink(missing_ok=True)


def _quem_fala(W, cid, plan, passo, trava, estilo, higgs, lote_id):
    """Quem fala no vídeo horizontal do corte: pela VOZ + ROSTO (falante.medir_voz) e, se isso não for confiável, pela boca × voz.
    Põe o recorte em quem fala nos planos abertos (sem IA) e manda cobrir os trechos em que a tela mostra quem não fala (o
    episódio editado mostra quem só reage). Os trechos ficam em work/<cid>/quem_fala.json (no Canal 2 o motion cobre com foto)."""
    if trava and trava.livres is not None and not ({"enquadramento", "broll"} & trava.areas):
        return
    registro = W / "work" / cid / "quem_fala.json"
    registro.unlink(missing_ok=True)
    passo("Quem está falando (montando o vídeo horizontal)")
    base = _base_do_corte(W, cid)
    if not base:
        log("quem fala do", cid, ": sem o vídeo horizontal; não medido")
        return
    try:
        tr_dur = float(json.loads((W / "work" / cid / "transcript.json").read_text(encoding="utf-8")).get("duration") or 0)
    except (OSError, ValueError, TypeError):
        tr_dur = 0
    bd = ffprobe_dur(base) or 0
    if tr_dur and abs(bd - tr_dur) > 1.0:
        log("quem fala do", cid, ": base.mov ({:.1f} s) fora da linha do tempo do corte ({:.1f} s); não medido".format(bd, tr_dur))
        return
    pode_recortar = not trava or trava.livres is None or "enquadramento" in trava.areas
    so_registra = formato_canal2(estilo) or (trava and trava.livres is not None and "broll" not in trava.areas)
    passo("Quem está falando (voz + rosto)")
    try:
        mapa = mapa_do_episodio(W.parent)
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base), "--voz"]
                           + (["--mapa", str(mapa), "--frases", str(W / "work" / cid / "transcript.json")] if mapa else []),
                           capture_output=True, text=True, timeout=1500)
        med = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {"ok": False, "motivo": (r.stderr or "sem saída")[-200:]}
    except Exception as e:
        med = {"ok": False, "motivo": str(e)[:200]}
    if med.get("ok"):
        pl = json.loads(plan.read_text(encoding="utf-8"))
        mexeu, fora = _recorte_na_voz(pl, med, bd, pausas_do_corte(W / "work" / cid))
        if mexeu and pode_recortar:
            plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        log("quem fala do", cid, "(voz + rosto, {}, acerto {}):".format(med.get("modo"), med.get("acerto")), "recorte movido para quem fala em",
            mexeu if pode_recortar else 0, "shot(s); close de quem não fala em", fora or "nenhum")
        pl = json.loads(plan.read_text(encoding="utf-8"))
        resta = _sem_cobertura(fora, pl)
        registro.write_text(json.dumps({"modo": med.get("modo"), "falas": med.get("falas"), "fora": resta}, ensure_ascii=False), encoding="utf-8")
        if resta and not so_registra:
            _cobrir_fora(W, cid, pl, resta, [[a, b] for a, b, _ in med.get("falas") or []], passo, higgs, lote_id)
        return
    log("quem fala do", cid, ": voz + rosto sem confiança (" + str(med.get("motivo")) + "); vai pela boca")
    for rodada in range(2):
        passo("Quem está falando (boca × voz)")
        try:
            r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base)], capture_output=True, text=True, timeout=900)
            res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
        except Exception as e:
            log("quem fala do", cid, "não rodou:", e)
            return
        planos = res.get("planos") or []
        if not planos:
            log("quem fala do", cid, ": o detector de boca não devolveu nada", (r.stderr or "")[-200:])
            return
        pl = json.loads(plan.read_text(encoding="utf-8"))
        mexeu = 0
        if pode_recortar:
            for p in planos:   # câmera aberta (2+ rostos) com falante claro: recorte nele, sem empilhar
                if p.get("estado") != "falando" or len(p.get("rostos") or []) < 2:
                    continue
                cx = p["rostos"][p["falante"]]["cx"]
                for lista in (pl.get("shots") or [], pl.get("_base_shots") or []):
                    for sh in lista:
                        t = float(sh.get("start") or 0)
                        if p["ini"] - 0.05 <= t < p["fim"] - 0.05 and (sh.get("stack") or abs(float(sh.get("cx") or 0.5) - cx) > 0.06):
                            sh.pop("stack", None)
                            sh["cx"] = round(cx, 3)
                            mexeu += 1
        if mexeu:
            plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
            log("quem fala do", cid, ": recorte movido para quem fala em", mexeu, "shot(s)")
        fq = res.get("fora_de_quadro") or []
        if sum(b - a for a, b in fq) > bd / 3:   # a boca tapada pelo microfone vira "ninguém fala" (l19c05: 30 de 36 s); não confia
            if formato_canal2(estilo) and not (trava and trava.livres is not None) and sum(b - a for a, b in fq) >= FORA_TUDO * bd:
                # Zeca, o corte todo: não é o microfone, quem fala não aparece (lote 20). Titeu e ajustes seguem como antes.
                log("quem fala do", cid, ": boca × voz diz falante fora da imagem em", round(sum(b - a for a, b in fq), 1), "de", round(bd, 1), "s")
                raise SemFalante("Não produzido: quem fala não aparece na imagem em quase todo o corte (o vídeo do episódio mostra "
                                 "só quem ouve). Escolha outro trecho ou peça o ajuste dizendo como cobrir.")
            else:
                log("quem fala do", cid, ": boca × voz diz falante fora da imagem em", round(sum(b - a for a, b in fq), 1),
                    "de", round(bd, 1), "s; ignorado (falso alarme, microfone na frente da boca)")
                return
        resta = _sem_cobertura(fq, pl)
        if not resta:
            return
        log("quem fala do", cid, ": falante fora da imagem em", resta)
        if rodada == 1 or so_registra:
            if rodada == 0:
                registro.write_text(json.dumps({"modo": "boca", "fora": resta}, ensure_ascii=False), encoding="utf-8")
            return
        _cobrir_fora(W, cid, pl, resta, [[p["ini"], p["fim"]] for p in planos if p.get("estado") == "falando"], passo, higgs, lote_id)


CONFERE_GANCHO = """Abra com Read a imagem {foto} — é a FOTO DO GANCHO de um corte de podcast para donos de restaurante e delivery
(ela aparece em tela cheia nos primeiros segundos, junto com a headline).
Headline: "{headline}"
Começo da fala: "{fala}"
{pedido}Reprove (ok=false) se QUALQUER uma valer:
- não mostra a coisa concreta da headline/fala (se citam iFood, pizza, entregador, cardápio, cozinha, motoboy, a foto mostra ISSO);
- é foto genérica de banco (aperto de mão, escritório, gráfico, pessoa sorrindo para a câmera) quando a fala cita algo concreto;
- tem texto legível, logo de outra marca, marca d'água, moldura ou cara de imagem gerada (dedos/rostos deformados);
- é um rosto em close que pode ser confundido com alguém do podcast.
Responda APENAS com JSON: {{"ok": true|false, "motivo": "uma linha dizendo o que a foto mostra e por que serve ou não"}}"""


def conferir_gancho(W, cid, plan, pedido=""):
    """Problema da foto do gancho (texto) ou None: falta a foto ou ela não combina com a headline/fala (o Claude olha a foto).
    Felipe, 09/11/2026: "trocar a foto do gancho" foi o pedido de ajuste mais repetido da semana (7×), mais "sem foto no início"."""
    try:
        pl = json.loads(Path(plan).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    hook = pl.get("hook") or {}
    if not hook or not float(hook.get("duration") or 0):
        return None   # formato sem gancho com foto
    g = _foto_gancho(plan, W)
    if not g or not g.is_file():
        return "FOTO DO GANCHO: falta (o corte começa sem foto; ponha uma foto que mostre o assunto da headline)"
    cache = W / "work" / cid / "gancho_conferido.json"
    h = _sha_arq(g) + ("|" + pedido if pedido else "")
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if c.get("sha") == h:
            return c.get("problema")
    except (OSError, ValueError):
        pass
    try:
        ws = json.loads((W / "work" / cid / "transcript.json").read_text(encoding="utf-8")).get("words") or []
        fala = " ".join(w.get("w") or "" for w in ws[:30])
    except (OSError, ValueError):
        fala = ""
    try:
        # (1.83.0) o editor pediu uma foto específica: vale o pedido dele (antes a regra "mostra a coisa concreta" reprovava o
        # "dono com raiva" pedido e trocava por um cozinheiro genérico, corte 627)
        ped = ("O EDITOR PEDIU ESTA FOTO: \"{}\". Aprove se a foto mostra o que ele pediu, mesmo que não cite restaurante; "
               "reprove se não mostrar. As regras de texto legível, logo, marca d'água e rosto confundível continuam valendo.\n".format(pedido)) if pedido else ""
        r = json_final(claude(CONFERE_GANCHO.format(foto=g, headline=(pl.get("headline") or "").replace("|", " "), fala=fala, pedido=ped),
                              W, "sonnet", limite=300, trabalho="conferir_gancho"))
    except Exception as e:
        log("conferência da foto do gancho do", cid, "não rodou:", e)
        return None
    prob = None if r.get("ok", True) else "FOTO DO GANCHO ({}): não combina — {}".format(g.name, r.get("motivo") or "")
    cache.write_text(json.dumps({"sha": h, "problema": prob, "motivo": r.get("motivo")}, ensure_ascii=False), encoding="utf-8")
    if prob:
        log("foto do gancho do", cid, "reprovada:", r.get("motivo"))
    return prob


def garantir_broll(W, cid, plan, passo, higgs, lote_id, pedido_gancho=""):
    """Troca (com o Claude) o b-roll repetido ou parado e a foto do gancho que não combina; o b-roll que ainda sobrar sai do
    plano: sem b-roll é melhor que repetido ou foto."""
    for _ in range(2 if (higgs or _bancos()) else 0):   # sem Higgsfield, a troca usa o banco grátis
        probs = problemas_broll(W, cid, plan)
        pg = conferir_gancho(W, cid, plan, pedido_gancho)
        if pg and pedido_gancho:
            pg += " (o editor pediu: {})".format(pedido_gancho)
        if pg:
            probs.append((None, pg))
        if not probs:
            return
        passo("Trocando b-roll repetido ou parado")
        log("b-roll do", cid + ":", "; ".join(x for _, x in probs)[:600])
        try:
            claude(TROCA_BROLL.format(cid=cid, W=W, lista="\n".join("- " + x for _, x in probs), banco=foto_banco(),
                                      regras=REGRAS_BROLL.format(pexels=_pexels(), bib=BIBLIOTECA_CW, proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum")),
                   W, "sonnet", ao_passo=passo, limite=1800, higgs=higgs, higgs_lote=lote_id)
        except Exception as e:
            log("troca de b-roll do", cid, "falhou:", e)
    probs = problemas_broll(W, cid, plan)
    if probs:
        if any(b is None for b, _ in probs):
            log("foto do gancho do", cid, "continua repetida depois da troca")
        ruins = {(str(b.get("file")), float(b.get("start") or 0)) for b, _ in probs if b is not None}
        pl = json.loads(plan.read_text(encoding="utf-8"))
        pl["broll"] = [b for b in pl.get("broll") or [] if (str(b.get("file")), float(b.get("start") or 0)) not in ruins]
        plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        log("b-roll do", cid, "tirado do plano:", "; ".join(x for _, x in probs)[:600])


def registrar_broll(W, cid, plan):
    """Marca os b-rolls do corte entregue como usados (outro corte não pode repetir)."""
    import fcntl
    try:
        BROLL_REGISTRO.parent.mkdir(parents=True, exist_ok=True)
        with open(str(BROLL_REGISTRO) + ".trava", "w") as trava:
            fcntl.flock(trava, fcntl.LOCK_EX)
            try:
                usados = json.loads(BROLL_REGISTRO.read_text())
            except FileNotFoundError:
                usados = {}
            except ValueError:   # registro estragado: guarda uma cópia antes de recomeçar (o histórico não some sem rastro)
                shutil.copy2(BROLL_REGISTRO, str(BROLL_REGISTRO) + ".estragado")
                log("registro de b-roll estragado; cópia em", str(BROLL_REGISTRO) + ".estragado")
                usados = {}
            for p in _arquivos_do_corte(Path(plan).parent, W):
                if p.is_file():
                    usados[_sha_arq(p)] = {"corte": cid, "arquivo": p.name}
            gravar_atomico(BROLL_REGISTRO, json.dumps(usados, ensure_ascii=False))
    except Exception as e:
        log("registro de b-roll do", cid, "falhou:", e)


# ------------------------------------------------------------------------------------------- ajuste garantido
CONFERE = """Conferência de um AJUSTE pedido pelo editor no corte "{titulo}".
Pedido do editor: {pedido}
{prints}Quadros do corte já refeito (com o tempo no nome do arquivo; os primeiros são o começo do vídeo, onde ficam gancho, headline e foto de capa): {quadros}
Abra os prints (se houver) e os quadros e responda com honestidade se o pedido foi ATENDIDO no corte novo.
Julgue cada parte do pedido no quadro em que ela aparece (o que é do gancho/headline/capa, julgue nos quadros do começo).
Se o pedido era mostrar quem fala e essa pessoa não aparece em nenhuma câmera do vídeo original naquele momento, cobrir o trecho
com B-roll ou foto (ou tirar a fala) conta como atendido; diga isso no motivo.
Diga também PARA ONDE vai a lição que o pedido ensina ("destino"):
- "estilo": regra de edição que vale para os próximos cortes deste estilo. Escreva-a curta e geral, no imperativo, sem citar este
  corte (ex.: "Headline do gancho em Montserrat Bold, fundo branco e texto preto, com sombra fraca").
- "dicionario": grafia de nome próprio, marca ou termo na legenda (ex.: "Glauton com u"). Preencha "certo" (como se escreve) e
  "errados" (como saiu errado); não escreva lição.
- "pontual": vale só para este corte (trocar esta foto, tirar esta fala, refazer porque ficou ruim). Lição vazia.
Responda APENAS com JSON: {{"atendido": true|false, "motivo": "uma linha do que você viu", "destino": "estilo|dicionario|pontual",
"licao": "regra geral ou vazio", "certo": "", "errados": [], "categoria": "corte|legenda|visual|audio|conteudo|marca|outro"}}"""


def baixar_prints(c, pasta):
    """Prints anexados ao pedido de ajuste → arquivos na pasta do corte."""
    caminhos = c.get("ajuste_imagens") or []
    if not caminhos:
        return []
    import urllib.request
    import kit
    destino = pasta / "prints_ajuste"
    destino.mkdir(exist_ok=True)
    saida = []
    try:
        links = kit._funcao({"acao": "ajuste", "caminhos": caminhos}).get("links") or {}
    except Exception as e:
        log("prints do ajuste:", e)
        return []
    for i, (cam, url) in enumerate(links.items()):
        arq = destino / "print{}{}".format(i + 1, Path(cam).suffix or ".png")
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                arq.write_bytes(r.read())
            saida.append(arq)
        except OSError:
            pass
    return saida


def texto_prints(prints):
    return ("Prints que o editor mandou mostrando o problema (abra e veja): {}\n".format(", ".join(str(x) for x in prints))) if prints else ""


def _tempo_da_frase(pedido, transcript):
    """Segundo do corte em que começa a frase citada entre aspas no pedido (ou None)."""
    try:
        words = json.loads(Path(transcript).read_text(encoding="utf-8"))["words"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    limpa = lambda x: re.sub(r"[^\w]", "", x.lower())
    for m in re.finditer(r"[\"'“‘]([^\"'”’]{6,})[\"'”’]", pedido or ""):
        alvo = [limpa(x) for x in m.group(1).split() if limpa(x)]
        if not alvo:
            continue
        ws = [limpa(w["w"]) for w in words]
        n = min(len(alvo), 4)
        for i in range(len(ws) - n + 1):
            if sum(ws[i + k] == alvo[k] for k in range(n)) >= n - 1:
                return float(words[i]["start"])
    return None


HIGGS_LIVRE = 100000   # 28/10/2026: o Felipe tirou o limite de Higgsfield da esteira (o orçamento do lote não trava mais)


def higgs_do_lote(lote):
    """Gerações de Higgsfield liberadas para o lote: sem limite desde 28/10/2026 (o campo do lote fica só como registro)."""
    return HIGGS_LIVRE


def higgs_restante(lote):
    """Gerações de Higgsfield que ainda cabem no orçamento do lote (o mesmo contador do gancho de permissão)."""
    arq = BASE / ".higgs" / "lote-{}".format(lote["id"])
    try:
        usados = int(arq.read_text())
    except (OSError, ValueError):
        usados = 0
    return higgs_do_lote(lote) - usados, usados


def quadros_do_ajuste(video, pedido, pasta, transcript=None, extra=()):
    """Quadros do trecho citado no pedido (ex.: "0:18 até 0:29" ou uma frase entre aspas); sem nada citado, 5 quadros espalhados."""
    dur = ffprobe_dur(video) or 60
    tempos = []
    t_frase = _tempo_da_frase(pedido, transcript) if transcript else None
    if t_frase is not None:
        tempos = [max(0, t_frase - 0.5), t_frase + 0.3, t_frase + 1.0, min(dur - 0.1, t_frase + 2.0)]
    for m in re.finditer(r"(\d{1,2}):(\d{2})|(?:segundo|seg|s)\s*(\d{1,3})(?![:\d])", pedido or "", re.I):
        t = int(m.group(1)) * 60 + int(m.group(2)) if m.group(1) else int(m.group(3))
        if 0 <= t <= dur:
            tempos.append(t)
    if t_frase is not None:
        pass
    elif len(tempos) >= 2:
        a, b = min(tempos), max(tempos)
        tempos = [a + (b - a) * k / 4 for k in range(5)]
    elif tempos:
        tempos = [max(0, tempos[0] - 1), tempos[0], min(dur - 0.1, tempos[0] + 1.5)]
    else:
        tempos = [dur * k / 6 for k in range(1, 6)]
    fim_v = [dur - 1.5, dur - 0.4]   # o FIM sempre entra (no corte 71 a conferência não viu os últimos 7 s e não pôde julgar)
    if PEDE_FIM.search(pedido or ""):
        fim_v += [dur - 4.0, dur - 3.0, dur - 2.2, dur - 0.9, dur - 0.15]
    tempos = sorted(set([0.4, 1.5, 3.0] + [round(t, 1) for t in list(tempos) + fim_v + [x for x in extra if 0 <= x <= dur] if t >= 0]))   # o começo (gancho, headline, foto de capa) sempre entra
    destino = pasta / "conferencia"
    shutil.rmtree(destino, ignore_errors=True)
    destino.mkdir()
    saida = []
    for t in tempos:
        arq = destino / "quadro_{:05.1f}s.jpg".format(t)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", "{:.2f}".format(t), "-i", str(video), "-frames:v", "1", "-vf", "scale=540:-2", str(arq)],
                       env=dict(os.environ, PATH="/usr/local/bin:" + os.environ.get("PATH", "")))
        if arq.exists():
            saida.append(arq)
    return saida


def termos_citados(pedido, transcript):
    """Momentos em que aparecem os termos que o editor citou (R$, nomes, "texto entre aspas"): a conferência olha esses quadros."""
    try:
        ws = json.loads(Path(transcript).read_text(encoding="utf-8")).get("words") or []
    except (OSError, ValueError, TypeError):
        return []
    p = pedido or ""
    termos = {a or b for a, b in re.findall(r'"([^"]{2,30})"|“([^”]{2,30})”', p)}           # texto entre aspas
    termos |= set(re.findall(r"[A-Z]\$", p))                                                # R$, U$
    termos |= set(re.findall(r"(?<![.!?]\s)(?<!^)\b[A-ZÁÉÍÓÚ][a-záéíóúãõç]{3,}\b", p))      # Nome próprio no meio da frase
    termos = {t.lower() for t in termos if t}
    ts = []
    for t in sorted(termos):
        ts += [float(w["start"]) + 0.15 for w in ws if t in (w.get("w") or "").lower()][:3]
    return sorted(set(ts))[:6]


def legendas_que_sairam(work):
    """O texto real das legendas do corte (com o tempo), para conferir pedido de legenda sem depender de acertar o quadro."""
    for nome in ("captions_final.ass", "captions.ass"):
        f = Path(work) / nome
        if f.exists():
            linhas = []
            for l in f.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"Dialogue: 1,(\d+):(\d+):(\d+\.\d+),[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,(.*)", l) or \
                    re.match(r"Dialogue: 0,(\d+):(\d+):(\d+\.\d+),[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,(.*)", l)
                if m:
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    txt = re.sub(r"\{[^}]*\}", "", m.group(4)).strip()
                    if txt and (not linhas or linhas[-1][1] != txt):
                        linhas.append((t, txt))
            return "\n".join("{}:{:04.1f} {}".format(int(t) // 60, t % 60, x) for t, x in linhas)[:6000]
    return ""


PEDE_FIM = re.compile(r"final|finaliz|termin|acab|fim\b|cort(ou|ando|a) (a fala|o que|no meio)", re.I)
PEDE_QUEM = re.compile(r"enquadr|quem (est[aá] |t[aá] )?fal|pessoa errada|c[aâ]mera|n[aã]o (est[aá] |t[aá] )?falando|foc", re.I)


def medicoes(video, pedido, mapa=None, frases=None, work=None):
    """O que dá para MEDIR no vídeo sobre o pedido (vai para a conferência e para a correção): a voz no fim e quem fala na tela.
    Quem fala: pela voz + rosto contra o mapa do episódio quando ele existe (12/11/2026: o detector de boca acusou o convidado
    "de boca fechada" num quadro e a conferência deu "não atendido" no l46c03, com a medida pela voz em 0% de pessoa errada)."""
    linhas = []
    if PEDE_FIM.search(pedido or ""):
        try:
            import qc_video
            f = qc_video.fim(video)
            if f.get("db_fim") is not None:
                linhas.append("Fim do vídeo: a voz nos últimos 0,3 s está em {} dB (fala do corte: {} dB) → {}.".format(
                    f["db_fim"], f["db_fala"], "A FALA AINDA ESTÁ ACONTECENDO NO ÚLTIMO INSTANTE (corta a pessoa)" if f["voz_ate_o_fim"]
                    else "termina em silêncio/respiro"))
        except Exception as e:
            log("medição do fim falhou:", e)
    pe = pessoa_errada(video, mapa, frases) if mapa and PEDE_QUEM.search(pedido or "") else None
    pe = _sem_os_pedidos(pe, work) if pe and work else pe   # onde o editor disse quem aparece, a decisão é dele
    if pe is not None:
        linhas.append("Quem aparece × quem fala no vídeo novo, pela VOZ e pelo ROSTO de cada pessoa (mapa do episódio; vale mais que a boca "
                      "num quadro, que fecha no meio da fala): {}.".format(
                          "PESSOA ERRADA NA TELA em " + ", ".join("{:.1f}–{:.1f} s".format(a, b) for a, b in pe[1]) if pe[1]
                          else "nenhum trecho com a pessoa errada na tela"))
    elif PEDE_QUEM.search(pedido or ""):
        try:
            r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(video)], capture_output=True, text=True, timeout=900)
            res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
            pls = res.get("planos") or []
            errada = [p for p in pls if p.get("estado") == "fora_de_quadro" and p.get("rostos")]   # rosto na tela, mas não é quem fala
            cobre = [p for p in pls if p.get("estado") == "fora_de_quadro" and not p.get("rostos")]   # sem rosto: b-roll/foto (ok)
            fal = [p for p in pls if p.get("estado") == "falando"]
            trechos = lambda ps: ", ".join("{:.1f}–{:.1f} s".format(p["ini"], p["fim"]) for p in ps)
            linhas.append("Detector boca × voz no vídeo novo: {} plano(s) com quem fala na tela; {}{}.".format(
                len(fal), ("PESSOA ERRADA NA TELA (aparece rosto, mas quem fala é outra pessoa) em: " + trechos(errada)) if errada
                else "nenhum trecho com a pessoa errada na tela", ("; sem rosto (b-roll/foto cobrindo a fala, ok): " + trechos(cobre)) if cobre else ""))
        except Exception as e:
            log("medição de quem fala falhou:", e)
    return ("\nMEDIÇÕES AUTOMÁTICAS DO VÍDEO NOVO (medidas, não estimadas; pesam mais que a impressão de um quadro):\n" + "\n".join(linhas)) if linhas else ""


def itens_de_som(itens):
    """Itens do ajuste que só se conferem ouvindo (trilha, efeito, volume). Fala cortada no fim tem medida própria (PEDE_FIM)."""
    som = {"trilha", "audio"}
    return [i for i in itens or [] if "trilha" in i["areas"]
            or ("audio" in i["areas"] and i["areas"] <= som | {"corte"} and not PEDE_FIM.search(i["pedido"] or ""))]


def conferir_som(c, video, itens):
    """(1.87.6) Quadro não tem som: o pedido de trilha era sempre "não atendido" e a esteira refazia à toa (CW Cast #56, 17/12/2026).
    Compara o áudio com o da versão anterior. Devolve (igual, ouvir): os itens em que nada mudou e os que alguém precisa ouvir."""
    antes = Path(c.get("arquivo") or "")
    igual, ouvir = [], []
    for i in itens:
        r = None
        try:
            if antes.is_file() and antes.resolve() != Path(video).resolve():
                import qc_video
                r = qc_video.som_mudou(antes, video, i["t0"], i["t1"])
        except Exception as e:
            log("medição do som falhou:", e)
        # com outra área no item, o acerto pode ter sido na imagem: som igual não prova que faltou fazer
        (igual if r == "igual" and i["areas"] <= {"trilha", "audio"} else ouvir).append(dict(i, som=r))
    return igual, ouvir


def trilha_antes_depois(c, work):
    """O que mudou na trilha entre o plano da versão anterior e o de agora, para quem vai ouvir ("a trilha entrava em 4,0 s e agora entra em 9,4 s")."""
    arq = Path(c.get("arquivo") or "")
    try:
        a, d = [json.loads(f.read_text(encoding="utf-8")).get("music") or {} for f in (arq.parent / arq.stem / "plan.json", Path(work) / "plan.json")]
        seg = lambda x: "{:.1f} s".format(float(x)).replace(".", ",")
        partes = []
        if a.get("file") and d.get("file") and a["file"] != d["file"]:
            partes.append("a música foi trocada")
        if a.get("start") is not None and d.get("start") is not None and abs(float(a["start"]) - float(d["start"])) >= 0.1:
            partes.append("a trilha entrava em {} e agora entra em {}".format(seg(a["start"]), seg(d["start"])))
        if a.get("db") is not None and d.get("db") is not None and abs(float(a["db"]) - float(d["db"])) >= 0.5:
            partes.append("a trilha ficou mais " + ("alta" if float(d["db"]) > float(a["db"]) else "baixa"))
        return "; ".join(partes)
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def julgar_som(r, itens, som, igual, ouvir, plano=""):
    """Junta a medida do som à resposta dos quadros. r["ouvir"] = o resto do pedido ficou, falta alguém ouvir (não refaz o vídeo)."""
    nome = lambda i: (_mm(i["t0"]) + " " if i["t0"] is not None else "") + "\"" + (i["pedido"] or "")[:80] + "\""
    if len(som) == len(itens) and all(i["areas"] <= {"trilha", "audio", "corte"} for i in som):
        r["atendido"], r["motivo"] = True, ""   # só som: o que a IA achou dos quadros não vale
    visual = bool(r.get("atendido"))
    notas = [r["motivo"]] if r.get("motivo") else []
    if ouvir:
        mudou = all(i["som"] == "mudou" for i in ouvir)
        notas.insert(0 if visual else len(notas), "ouça " + "; ".join(nome(i) for i in ouvir)
                     + " ({})".format(plano or ("o som mudou em relação à versão anterior" if mudou else "não deu para medir a mudança")))
    if igual:
        notas.insert(0, "o som ficou igual ao da versão anterior em " + "; ".join(nome(i) for i in igual))
    r["motivo"] = ". ".join(notas)
    r["ouvir"] = visual and not igual and bool(ouvir)
    r["atendido"] = visual and not igual and not ouvir
    return r


def conferir_ajuste(c, video, pasta, prints, passo, transcript=None, extra=()):
    """O Claude olha os quadros do trecho e diz se o pedido foi atendido. Devolve o dict da resposta."""
    passo("Conferindo se o ajuste foi atendido")
    extra = list(extra) + termos_citados(c.get("ajuste"), transcript)
    quadros = quadros_do_ajuste(video, c.get("ajuste"), pasta, transcript, extra)
    leg = legendas_que_sairam(Path(transcript).parent) if transcript and "legenda" in areas_do_ajuste(itens_ajuste(c.get("ajuste"))) else ""
    work = Path(transcript).parent if transcript else Path(video).parent.parent / "work" / Path(video).stem
    mapa = mapa_do_episodio(work.parent.parent.parent) if PEDE_QUEM.search(c.get("ajuste") or "") else None
    med = medicoes(video, c.get("ajuste"), mapa, work / "transcript.json" if mapa and mesma_linha_do_tempo(video, work) else None, work)
    duv, imp = aviso_enquadramento(work)
    if imp:   # o lado pedido foi aplicado direto no recorte: o detector de boca não decide se o pedido foi atendido
        med += ("\nENQUADRAMENTO PELA PESSOA PEDIDA: " + imp + ". Nesses trechos o recorte foi posto na pessoa pedida (lado: pela "
                "posição; host/convidado: pelo rosto, o host é quem também aparece em outros episódios do CW Cast), sem o detector. "
                "Julgue pelos quadros se o recorte mudou para uma pessoa inteira e bem enquadrada nesses trechos (ou se ficou coberto "
                "com b-roll quando a pessoa pedida não estava na imagem), e não pela medição de quem fala.")
    if duv:
        med += "\nAVISO: " + duv + "."
    itens = itens_ajuste(c.get("ajuste"))
    som = itens_de_som(itens)
    igual, ouvir = conferir_som(c, video, som) if som else ([], [])
    if som:
        med += ("\nSOM: trilha, efeito e volume são conferidos à parte, pelo áudio. NÃO julgue o som (quadro não tem som) nem dê false por causa "
                "dele: \"atendido\" vale só para o que se vê. Se o pedido for só de som, responda true.")
    try:
        r = json_final(claude(CONFERE.format(titulo=c["titulo"], pedido=c.get("ajuste"), prints=texto_prints(prints),
                                             quadros=", ".join(str(q) for q in quadros))
                              + ("\nTEXTO DAS LEGENDAS COMO SAÍRAM NO CORTE NOVO (tempo e texto de cada legenda; use isto para julgar pedido de "
                                 "legenda em todo o corte, não só nos quadros):\n" + leg if leg else "") + med, pasta, "sonnet", ao_passo=passo, limite=600))
    except Exception as e:
        r = {"atendido": False, "motivo": "não consegui conferir ({})".format(e)}
    if som:
        r = julgar_som(r, itens, som, igual, ouvir, trilha_antes_depois(c, work) if any("trilha" in i["areas"] for i in ouvir) else "")
        if ouvir:
            med += "\nO som destes itens já foi mexido, NÃO mexa nele de novo: " + "; ".join(i["pedido"] for i in ouvir)
    r["_medicoes"] = med
    return r


def registrar_conferencia(c, r, cid, work=None):
    ok, ouvir = bool(r.get("atendido")), bool(r.get("ouvir")) and not r.get("atendido")
    # "confira de ouvido" vai como "nao" no banco: assim não entra na aprovação automática (a Central mostra pelo começo da nota)
    srv("corte", id=c["id"], ajuste_conferido="sim" if ok else "nao", ajuste_nota=(("CONFIRA DE OUVIDO: " if ouvir else "") + (r.get("motivo") or ""))[:500])
    if work:   # pedido não atendido vai para a prévia MARCADO (antes ia calado; l46c03 e l46c05, 12/11/2026)
        Path(work, "conferencia.json").write_text(json.dumps({"atendido": ok, "ouvir": ouvir, "motivo": r.get("motivo") or ""}, ensure_ascii=False), encoding="utf-8")
    destino = (r.get("destino") or "estilo").lower()
    try:
        if destino == "dicionario" and (r.get("certo") or "").strip():   # nome próprio vai para o dicionário das legendas, não para a receita
            srv("glossario", certo=r["certo"].strip()[:80], errados=[str(x)[:80] for x in (r.get("errados") or [])][:8], obs="ajuste do corte " + cid)
        elif destino == "estilo" and len(r.get("licao") or "") >= 5:   # regra do estilo (o banco não repete lição quase igual)
            srv("licao", texto=r["licao"][:500], categoria=r.get("categoria") or "", kit="cw-cast", ref="corte " + cid, pedido=c.get("ajuste") or "",
                corte_id=c["id"])   # o banco acha o estilo pelo lote (lote de teste de estilo não mexe na receita)
    except Exception as e:   # a lição é bônus: não derruba a entrega do corte
        log("lição do corte", cid, "não foi gravada:", e)


CAMERAS = """Mapa de câmeras do episódio (estilo do Timeu), na pasta {W}. O script já separou as câmeras do episódio e montou a folha
work/eps/ep/cameras.jpg (um quadro por câmera, com grade). Abra SÓ essa imagem e, para cada câmera (C1, C2, …), grave o centro do
enquadramento vertical pelo CORPO de quem aparece (cabeça e ombros inteiros, sem cortar ninguém; RE §5 em {ref}):
  python -I tools/episodio_preparar.py --out work/eps/ep --definir-camera C1 <cx> <cy> --descricao "quem aparece"
(cx/cy de 0 a 1; câmera aberta com duas pessoas: --dz 2.2 e cx de quem mais fala). Não faça mais nada.
Responda APENAS com JSON: {{"ok": true, "cameras": "C1=..., C2=..."}}"""
_PREP = threading.Lock()


def preparar_episodio_estilo(ep, W, janelas, passo):
    """Uma vez por lote: mapa de câmeras do episódio nos trechos do lote + cx/cy de cada câmera (o Claude olha a folha)."""
    epj = W / "work" / "eps" / "ep" / "episodio.json"
    marca = W / "work" / "eps" / "ep" / ".janelas"
    with _PREP:
        try:
            e = json.loads(epj.read_text())
        except (OSError, ValueError):
            e = {}
        ja = marca.read_text().strip() if marca.exists() else ""
        definidas = lambda d: bool(d.get("cameras")) and all(c.get("cx") is not None for c in d["cameras"])
        if e.get("src") and definidas(e) and (not janelas or ja == janelas):
            return
        passo("Mapa de câmeras do episódio")
        bruto = next((BASE / str(ep["id"])).glob("bruto.*"))
        env = dict(os.environ, PATH="/usr/local/bin:" + os.environ.get("PATH", ""))
        args = [sys.executable, "-I", "tools/episodio_preparar.py", "--src", str(bruto), "--transcricao", str(BASE / str(ep["id"]) / "transcricao.txt"),
                "--out", "work/eps/ep", "--refazer"] + (["--janelas", janelas] if janelas else [])
        r = subprocess.run(args, cwd=str(W), env=env, capture_output=True, text=True, timeout=3600)
        if r.returncode != 0 or not (W / "work" / "eps" / "ep" / "cameras.jpg").exists():
            raise Falhou("mapa de câmeras: " + (r.stderr or r.stdout)[-300:])
        claude(CAMERAS.format(W=W, ref=HOME / ".claude/skills/cw-estilo-cw-cast-timeu/references"), W, "sonnet", ao_passo=passo, limite=900)
        e = json.loads(epj.read_text())
        if not definidas(e):
            raise Falhou("as câmeras não foram definidas")
        marca.write_text(janelas or "")


def mmss_t(seg):
    seg = max(0.0, float(seg))
    h, r = divmod(seg, 3600)
    return "{}:{:02d}:{:05.2f}".format(int(h), int(r // 60), r % 60) if h else "{}:{:05.2f}".format(int(r // 60), r % 60)


# ------------------------------------------------------------------------------------------- motion design do Timeu-CW-01
# Camada de motion (pílulas, notificação, telas cheias na cor da marca, CTA) por cima do corte pronto do Titeu, com o motor
# timeu01 da skill motion-vox (cw-cortes). Se qualquer passo falhar, o corte segue sem a camada (nunca quebra a entrega).
def _motor_timeu():
    for r in sorted(HOME.glob(".claude/plugins/marketplaces/*/plugins/cw-cortes/skills/motion-vox/lib/timeu01/render.py")):
        return r
    return None


PLANO_MOTION = """Você é o diretor de motion do corte {cid} (CW Cast, estilo Timeu-CW-01, motion da skill motion-vox), sem ninguém olhando.
O corte já está PRONTO (câmera, legenda queimada, b-roll, trilha): {final} ({dur:.1f} s). Você só acrescenta MOTION DESIGN por cima.
A fala com os tempos do vídeo final está em {fala} (uma linha por legenda: início-fim | texto).
Leia o catálogo de peças e telas em {telas} e um plano aprovado de exemplo em {exemplo} (copie o jeito, nunca os textos/tempos).

Preencha {saida} (JSON; ele já existe com as chaves de configuração: mantenha-as) com "motion": [...] e "telas": [...].
O corte tem que ficar BEM animado (Felipe: "poderia ter mais motion, animação estilo do motion vox"):
- Uma peça a cada 5–7 s no corte INTEIRO (nenhuma nos 3 primeiros segundos; ~{n_pecas} peças neste corte), cada uma de 1,5 a 3 s,
  começando no instante em que a fala diz aquilo. VARIE os tipos, não só pílula:
  pilula (conceito em 1–4 palavras MAIÚSCULAS, icone e cor da paleta), notificacao (pedido/cliente/venda), lista (quando enumerar,
  itens entrando um a um), contador (quando falar número), etiqueta (preço, com risca_em/troca_em), balao no fim se pedir comentário.
- 1 a 2 "telas" cheias de motion (2,5–4 s) por corte: use as do catálogo que encaixem na fala (destaque para uma ideia forte sem número,
  comparacao para errado × certo, checklist, numero, barras, ranking, chat…). Nunca no momento emocional nem nos 3 primeiros segundos.
- POSIÇÃO (Felipe: "as tags estão bem no rosto"): o rosto ocupa de 0.15 a 0.62 da altura e a legenda queimada fica perto de 0.66.
  Toda peça fica ABAIXO da legenda: x 0.5, y entre 0.78 e 0.84 (faixa do peito). Peça grande (lista, notificação) use y 0.80–0.86
  e size menor. Nada acima de 0.72.
- Textos fiéis à fala, sem inventar dado. Nada de logo/cartão final.
Depois confira: rode
  python3 {motor} {saida} {final} {quadros} --quadros <tempos separados por vírgula: o meio de cada peça e de cada tela>
e abra {quadros}/folha.jpg. Se alguma peça tapar o rosto, encostar na legenda ou sair cortada, ajuste y/size e confira de novo
(no máximo 2 voltas). NENHUMA IMAGEM SE REPETE (regra do time): cada insert com uma imagem diferente, e é proibido usar arquivo que já entrou em outro corte
(proibidos: {proibidos}); imagem repetida é tirada automaticamente.
NÃO renderize o vídeo (é automático). Responda APENAS com JSON: {{"ok": true, "pecas": n, "notas": "uma linha"}}"""


PLANO_TELAS = """Você é o diretor de motion do corte {cid} (cortes do Glauton, perfil pessoal, marca Cardápio Web), sem ninguém
olhando. O corte já está PRONTO (câmera, legenda, b-roll): {final} ({dur:.1f} s). Você só acrescenta TELAS CHEIAS DE MOTION ANIMADO.
A fala com os tempos do vídeo final está em {fala} (uma linha por legenda: início-fim | texto).
Leia o catálogo de telas em {telas} e o plano de exemplo em {exemplo} (copie o jeito das "telas", nunca os textos/tempos).

Preencha {saida} (JSON; ele já existe com as chaves de configuração: mantenha-as) com "telas": [...] e "motion": [] (VAZIO).
Felipe (16/11/2026): nada de tagzinha/pílula/etiqueta/notificação pequena; motion ANIMADO de verdade, pelo menos UMA TELA A CADA
~10 s ({n_telas} telas neste corte), o resto do ritmo é b-roll:
- cada tela 2,5–4 s, começando no instante em que a fala diz aquilo; nunca nos 3 primeiros segundos; pelo menos 3 s entre telas;
- use o catálogo INTEIRO (são 20 tipos): funil, grafico, barras, conta, pizza, numero (contando), medidor, linha_tempo, ranking,
  comparacao, checklist, chat, comanda, celular, balanca, mapa, cliente_loja, tv_preco, fingir; "destaque" só se a fala não tiver
  nada que vire gráfico, e no máximo 1 por corte;
- Felipe (16/11/2026): os cortes estavam repetindo os mesmos motions. Cada tela do corte é de um tipo DIFERENTE, e estes tipos já
  saíram nos últimos cortes do Glauton: {usados}. NÃO os use; escolha entre os outros o que traduz a fala (dá para contar a mesma
  ideia de vários jeitos: um antes × depois vira barras, balanca, comparacao ou conta). Só repita um deles se nenhum outro couber;
- fundo "roxo" ou "amarelo" alternando;
- números e textos fiéis à fala (nada inventado; sem número dito, use tela sem número); títulos curtos (≤ 2 linhas de ~22 letras).
Depois confira: rode
  python3 {motor} {saida} {final} {quadros} --quadros <tempos separados por vírgula: o meio de cada tela>
e abra {quadros}/folha.jpg. Se algum texto sair cortado ou ilegível, ajuste (no máximo 2 voltas).
NÃO renderize o vídeo (é automático). Responda APENAS com JSON: {{"ok": true, "telas": n, "notas": "uma linha"}}"""


def _ass_t(x):
    h, m, s = x.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def fala_do_ass(ass):
    """Legendas do corte pronto (tempo do vídeo final): [(t0, t1, texto)]."""
    out, linhas = set(), [l.split(",", 9) for l in ass.read_text(encoding="utf-8", errors="ignore").splitlines() if l.startswith("Dialogue:")]
    linhas = [p for p in linhas if len(p) >= 10 and "\\p1" not in p[9]]   # desenhos (caixa do título) não são fala
    if any(p[3].strip() == "Cap" for p in linhas):   # só a legenda (a headline do gancho tem estilo próprio)
        linhas = [p for p in linhas if p[3].strip() == "Cap"]
    for p in linhas:
        txt = re.sub(r"\{[^}]*\}", "", p[9]).replace("\\N", " ").replace("\\n", " ").strip()
        try:
            t0, t1 = _ass_t(p[1]), _ass_t(p[2])
        except ValueError:
            continue
        if txt and t1 > t0:
            out.add((t0, t1, txt))   # cada frase vem em duas camadas (sombra e texto): uma só
    return sorted(out)


TELAS_USADAS = Path.home() / ".cw-cortes" / "telas_glautin.json"   # tipos de tela dos últimos cortes do Glautin (rodízio)


def telas_recentes(n=12):
    """Tipos de tela dos últimos cortes do Glautin, do mais recente para trás, sem repetir (até n)."""
    try:
        hist = json.loads(TELAS_USADAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for h in reversed(hist):
        for t in h.get("tipos") or []:
            if t not in out:
                out.append(t)
    return out[:n]


def guardar_telas(cid, tipos):
    try:
        hist = json.loads(TELAS_USADAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hist = []
    hist = [h for h in hist if h.get("cid") != cid] + [{"cid": cid, "tipos": tipos}]
    TELAS_USADAS.parent.mkdir(parents=True, exist_ok=True)
    TELAS_USADAS.write_text(json.dumps(hist[-30:], ensure_ascii=False), encoding="utf-8")


def motion_timeu(cid, W, work, final, previa, pasta, passo, so_telas=False):
    motor = _motor_timeu()
    ass = work / "captions.ass"
    if not motor or not final.exists() or not ass.exists():
        return
    try:
        fala = fala_do_ass(ass)
        if not fala:
            return
        pal = []
        for t0, t1, txt in fala:
            ws = txt.split()
            d = (t1 - t0) / len(ws)
            pal += [{"w": w, "t": round(t0 + i * d, 3), "e": round(t0 + (i + 1) * d, 3)} for i, w in enumerate(ws)]
        (work / "palavras_final.json").write_text(json.dumps(pal, ensure_ascii=False), encoding="utf-8")
        (work / "fala_final.txt").write_text("\n".join("{:.2f}-{:.2f} | {}".format(*x) for x in fala), encoding="utf-8")
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(final)],
                                   capture_output=True, text=True).stdout.strip() or 0)
        cenas, quadros = work / "cenas_motion.json", work / "quadros_motion"
        passo("Motion design (planejando as peças)")
        doc0 = {"so_motion": True, "sfx": True, "limpa_audio": False, "palavras": "palavras_final.json", "motion": [], "telas": [], "destaques": []}
        cenas.write_text(json.dumps(doc0, ensure_ascii=False), encoding="utf-8")   # a conferência com --quadros já sai sem legenda duplicada
        if so_telas:   # Glautin: só telas cheias animadas, uma a cada ~10 s (sem as tags pequenas)
            usados = telas_recentes()
            claude(PLANO_TELAS.format(cid=cid, final=final, dur=dur, fala=work / "fala_final.txt", telas=motor.parent / "TELAS.md",
                                      exemplo=motor.parent / "cenas_exemplo.json", saida=cenas, motor=motor, quadros=quadros,
                                      n_telas=max(2, round((dur - 3) / 10)), usados=", ".join(usados) or "nenhum"),
                   W, "sonnet", ao_passo=passo, limite=1200)
        else:
            claude(PLANO_MOTION.format(cid=cid, final=final, dur=dur, fala=work / "fala_final.txt", telas=motor.parent / "TELAS.md",
                                       exemplo=motor.parent / "cenas_exemplo.json", saida=cenas, motor=motor, quadros=quadros,
                                       n_pecas=max(4, int((dur - 3) / 6)), proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum"),
                   W, "sonnet", ao_passo=passo, limite=1200)
        doc = json.loads(cenas.read_text(encoding="utf-8"))
        if so_telas:
            doc["motion"] = []
        for m in doc.get("motion") or []:   # nunca no rosto: tudo na faixa do peito, abaixo da legenda queimada
            if m.get("tipo") != "balao" and float(m.get("y", 0.74)) < 0.76:
                m["y"] = 0.80
        doc = {"motion": doc.get("motion") or [], "telas": doc.get("telas") or [], "destaques": [],
               "so_motion": True, "sfx": True, "limpa_audio": False, "palavras": "palavras_final.json"}
        if not doc["motion"] and not doc["telas"]:
            return
        cenas.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        if so_telas:
            tipos = [t.get("tipo") for t in doc["telas"] if t.get("tipo")]
            repetidos = sorted({x for x in tipos if tipos.count(x) > 1} | (set(tipos) & set(usados)))
            if repetidos:
                log("telas do", cid, "repetem", ", ".join(repetidos))
            guardar_telas(cid, tipos)
        passo("Motion design (render)")
        saida = work / "{}_motion.mov".format(cid)
        env = dict(os.environ, TIMEU_SFX_BANCO=str(motor.parents[2] / "assets" / "sfx_banco"))
        r = subprocess.run([sys.executable, str(motor), str(cenas), str(final), str(saida)], cwd=str(work), env=env,
                           capture_output=True, text=True, timeout=3600)
        (pasta / "motor.log").open("a").write("\n$ motion timeu01\n{}\n{}\n".format(r.stdout[-2000:], r.stderr[-2000:]))
        if r.returncode or not saida.exists() or saida.stat().st_size < 100000:
            raise RuntimeError((r.stderr or r.stdout)[-300:])
        shutil.move(str(final), str(final.with_name(final.stem + "_sem_motion" + final.suffix)))
        shutil.move(str(saida), str(final))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                        "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
        log("motion do Timeu no", cid + ":", len(doc["motion"]), "peça(s),", len(doc["telas"]), "tela(s)")
    except Exception as e:
        log("motion do Timeu no", cid, "ficou de fora:", str(e)[-300:])


# ------------------------------------------------------------------------------------------- Glautin · Editorial (16/11/2026)
# Cortes do Glauton (CEO) para o perfil pessoal dele. Modelo "A · Editorial" escolhido pelo Felipe + cartão de número do "B":
# o corte do Titeu sai sem legenda/headline/logo/CTA (sem_legenda.py do CW-Fluido) e scripts/glautin.py desenha por cima.
PLANO_GLAUTIN = """Você é o Glautin, editor dos cortes do Glauton Santos (CEO da Cardápio Web) para o perfil PESSOAL dele no Instagram.
Ninguém está olhando: decida e responda. Corte "{titulo}", {dur:.1f} s. A fala do vídeo final (segundo: frase) está abaixo.
{fala}

Escreva o roteiro de motion do modelo Editorial (sóbrio, de revista de negócios, mas ANIMADO: Felipe pediu mais motion).
- titulo: 2 linhas curtas (até ~24 letras cada) com a ideia mais forte do corte, fiel à fala. A 2ª linha vai entre *asteriscos*
  (itálico dourado). Ex.: ["Entrevistei 10 gestores.", "*Nenhum sabia o ROI.*"]. Aparece nos primeiros 3,6 s.
- chaves: 5 a 9 palavras ditas na fala, uma por frase forte (substantivo ou verbo central; nunca artigo nem número).
- cenas: UMA PEÇA A CADA 6 A 8 s no corte inteiro depois do título (~{n_cenas} peças), sem sobrepor (0,6 s entre elas), começando
  quando a fala diz aquilo. Varie os tipos; textos fiéis à fala (pode limpar vício de linguagem, nunca inventar):
  * citacao  {{"tipo":"citacao","de":s,"ate":s,"texto":"a frase mais forte, até 12 palavras"}} 2,5–4 s; 1 ou 2 por corte; o vídeo
    desfoca e a frase entra grande. Use na frase de impacto (opinião, conclusão, virada).
  * palavra  {{"tipo":"palavra","de":s,"ate":s,"texto":"1 a 3 palavras"}} 1,5–2,5 s: o conceito do momento, grande no alto.
  * numero   {{"tipo":"numero","de":s,"ate":s,"valor":70,"prefixo":"R$ ","sufixo":"%","texto":"o que mede, até 6 palavras"}} 3–4 s;
    só número DITO; "de" ~0,8 s antes de ele dizer.
  * lista    {{"tipo":"lista","de":s,"ate":s,"itens":[["item curto",s],["item",s]]}} 2 a 4 itens (o s = quando cada um é dito),
    no máximo 8 s; só quando ele enumera passos, números ou exemplos.
  * zoom     {{"tipo":"zoom","de":s,"ate":s}} 0,6–1,5 s na frase de impacto (pode cair junto da fala, fora das outras peças); 2 a 4.
- nome_em: segundo (depois de 4 s, longe de uma citação) para aparecer "Glauton Santos · CEO Cardápio Web" por 3 s.
Responda APENAS com JSON: {{"titulo": ["...", "*...*"], "chaves": [...], "cenas": [...], "nome_em": s}}"""


# Glautin · Cinema escuro (17/11/2026, maquete claude.ai/artifact/S75Pt5hWYeMUHuXT3CrnuZ): scripts/glautin_cinema.py por cima do
# corte do Titeu sem legenda. Regra do Felipe: texto nunca em cima do rosto (o motor mede o rosto e põe tudo abaixo dele).
PLANO_CINEMA = """Você é o Glautin, editor dos cortes do Glauton Santos (CEO da Cardápio Web) para o perfil PESSOAL dele no Instagram.
Ninguém está olhando: decida e responda. Corte "{titulo}", {dur:.1f} s. A fala do vídeo final (segundo: frase) está abaixo.
{fala}

Escreva o roteiro de motion do estilo CINEMA ESCURO (calmo, de podcast premium: pouca coisa na tela, cada uma com peso).
A legenda de uma palavra já sai sozinha; o b-roll já está no vídeo. Você escreve só os EVENTOS de texto:
{{"de":s,"ate":s,"fundo":"video"|"escuro","lead":"linha fina, até 5 palavras","forte":[{{"texto":"...","t":s}}],
  "estilo":"serif"|"pesado","cor":"amarelo"|"branco","sub":{{"texto":"até 3 palavras","t":s}}|null,
  "conta":{{"de":0,"ate":200,"prefixo":"R$ ","sufixo":" mil","dur":0.8}}|null,"barra":30|null}}
Regras:
- O 1º evento é a abertura: de 0.2 a ~3 s, fundo "video", a ideia mais forte do corte ("lead" prepara, "forte" crava; ex.: lead
  "ninguém sabia" + forte "o que é ROI"), fiel à fala.
- Depois, UM evento a cada 7 a 10 s (~{n} no total), sem sobrepor e com pelo menos 2 s de respiro entre eles (só rosto e legenda).
  Nunca repita a mesma palavra forte em dois eventos.
- "lead" e "forte" são palavras DITAS, copiadas da fala (o código confere: "lead" que não está na fala sai, e o "forte" entra no
  segundo em que é dito). Paráfrase parece legenda errada parada na tela.
- "fundo":"escuro" (tela grafite) só no ÁPICE do corte: no máximo 2 por corte, de 1,5 a 4 s. O resto é "video".
- "forte" com 1 a 3 palavras (até ~14 letras), DITAS na fala, no segundo em que ele diz ("t"). Numa enumeração dele, até 3 itens
  em "forte" trocam no mesmo lugar (cada um no seu "t").
- "estilo":"serif" + "cor":"amarelo" para emoção, opinião, virada; "estilo":"pesado" para número, nome, conceito ("cor" branco ou
  amarelo; no máximo metade dos eventos em amarelo).
- Número dito ganha apoio: porcentagem → "barra" com o valor; valor em dinheiro ou quantidade → "conta" (o "forte" leva o número
  final escrito, ex. "R$ 200 mil"). Nunca invente número.
- "lead" e "sub" opcionais; textos fiéis à fala (pode limpar vício de linguagem, nunca inventar).
Responda APENAS com JSON: {{"eventos": [...]}}"""


def motion_glautin(cid, W, work, final, previa, pasta, passo, c, ep, reusar=False, modelo="editorial"):
    fluido = _motor_fluido()
    if not fluido or not final.exists():
        raise Falhou("Glautin: falta o motor sem legenda (motion-vox/cwfluido) neste servidor")
    lib = fluido.parent
    passo("Glautin (corte sem legenda)")
    r = subprocess.run([sys.executable, str(lib / "sem_legenda.py"), cid], cwd=str(W), capture_output=True, text=True, timeout=2400,
                       env=dict(os.environ, CW_SEM_TEXTO="1"))
    (pasta / "motor.log").open("a").write("\n$ glautin sem legenda\n{}\n{}\n".format(r.stdout[-1500:], r.stderr[-1500:]))
    sem = W / "saida" / "{}_sem_legenda.mov".format(cid)
    if r.returncode or not sem.exists():
        raise Falhou("Glautin: render sem legenda: " + (r.stderr or r.stdout)[-300:])
    passo("Glautin (tempo de cada palavra)")
    r = subprocess.run([sys.executable, str(lib / "palavras.py"), str(sem), str(work / "palavras_final.json")],
                       cwd=str(work), capture_output=True, text=True, timeout=900)
    if r.returncode:
        raise Falhou("Glautin: palavras: " + (r.stderr or r.stdout)[-300:])
    import glautin
    pal = json.loads((work / "palavras_final.json").read_text(encoding="utf-8"))
    ass = work / "captions_final.ass"
    ws = glautin.palavras_do_ass(ass, pal) if ass.exists() else pal
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(sem)],
                               capture_output=True, text=True).stdout.strip() or 0)
    if modelo == "cinema":
        motion_cinema(cid, W, work, final, previa, pasta, passo, c, sem, ws, dur, reusar)
        return
    roteiro = work / "glautin_plano.json"
    try:   # ajuste que não é sobre o motion: o mesmo título, as mesmas palavras e números de antes
        antigo = json.loads(roteiro.read_text(encoding="utf-8")) if reusar else None
    except (OSError, ValueError):
        antigo = None
    if antigo:
        r = antigo
    else:
        passo("Glautin (título, palavras-chave e números)")
        fala = "\n".join("{:.1f}: {}".format(b["de"], " ".join(w["w"] for w in b["ws"])) for b in glautin.blocos(ws))
        r = json_final(claude(PLANO_GLAUTIN.format(titulo=c.get("titulo") or "", dur=dur, fala=fala, n_cenas=max(3, int((dur - 4) / 7))),
                              W, "sonnet", ao_passo=passo, limite=900))
    nome_em = float(r.get("nome_em") or 5.0)
    plano = {"video": str(sem), "saida": str(W / "saida" / "{}_glautin.mp4".format(cid)), "palavras": ws,
             "titulo": {"linhas": (r.get("titulo") or [])[:2], "de": 0.2, "ate": 3.6}, "chaves": r.get("chaves") or [],
             "cenas": r.get("cenas") or [], "numeros": r.get("numeros") or [],
             "nome": {"texto": "Glauton Santos", "cargo": "CEO · Cardápio Web", "de": nome_em}}
    if isinstance(plano["titulo"]["linhas"], str):
        plano["titulo"]["linhas"] = [plano["titulo"]["linhas"]]
    roteiro.write_text(json.dumps({"titulo": plano["titulo"]["linhas"], "chaves": plano["chaves"], "cenas": plano["cenas"],
                                   "numeros": plano["numeros"], "nome_em": nome_em}, ensure_ascii=False, indent=1), encoding="utf-8")
    entrada = work / "glautin_render.json"
    entrada.write_text(json.dumps(plano, ensure_ascii=False), encoding="utf-8")
    passo("Render do Glautin (Editorial)")
    r = subprocess.run([sys.executable, str(AQUI / "glautin.py"), str(entrada)], capture_output=True, text=True, timeout=3600)
    (pasta / "motor.log").open("a").write("\n$ glautin.py\n{}\n{}\n".format(r.stdout[-1500:], r.stderr[-1500:]))
    saida = Path(plano["saida"])
    if r.returncode or not saida.exists() or saida.stat().st_size < 100000:
        raise Falhou("Glautin: render: " + (r.stderr or r.stdout)[-300:])
    shutil.move(str(final), str(final.with_name(final.stem + "_titeu" + final.suffix)))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(saida), "-c", "copy", str(final)], timeout=600)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                    "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
    log("Glautin no", cid + ":", len(plano["chaves"]), "palavra(s)-chave,", len(plano["cenas"]), "peça(s) de motion")


def aparar_outra_voz(video, palavras, dur):
    """Glautin: a voz de OUTRA pessoa no começo ou no fim do corte (l66c01 abria com "É azul." do entrevistador, e a câmera, certa,
    mostrava ele: parecia a pessoa errada). Mede a voz do Glauton no PRÓPRIO vídeo (a transcrição do episódio fica ~0,5 s fora do
    tempo do corte) e devolve (ini, fim) para aparar, num espaço entre palavras. Sem ficha ou na dúvida, não apara."""
    import pessoas
    f = pessoas.carregar("glauton")
    if not f or dur < 20:
        return 0.0, dur
    V = pessoas.VOZ_MESMA
    ini, fim = 0.0, dur
    try:
        cab = pessoas.voz_no_video(video, f, 0.0, 4.0)
        dele = [t for k, (t, x) in enumerate(cab) if x >= V and k + 1 < len(cab) and cab[k + 1][1] >= V]
        outros = [t for t, x in cab if dele and t < dele[0] and x < 0.4]
        if dele and outros and dele[0] >= 1.1:   # fala que não é dele antes da primeira fala dele
            alvo = dele[0] - 0.6
            ts = [float(w["t"]) for w in palavras if alvo - 0.4 <= float(w["t"]) <= dele[0]]
            ini = max(0.0, (ts[0] if ts else alvo) - 0.08)
        rab = pessoas.voz_no_video(video, f, max(0.0, dur - 4.0), dur)
        ultimo_dele = max((t for t, x in rab if x >= V), default=None)
        if rab and ultimo_dele is not None and rab[-1][0] - ultimo_dele >= 1.0 and min(x for t, x in rab if t > ultimo_dele) < 0.4:
            es = [float(w["e"]) for w in palavras if float(w["e"]) <= ultimo_dele + 0.3]
            fim = min(dur, (es[-1] if es else ultimo_dele) + 0.3)
    except Exception as e:
        log("voz do começo/fim do", Path(video).name, "não mediu:", e)
        return 0.0, dur
    if ini > 4.0 or fim - ini < 15:
        return 0.0, dur
    return round(ini, 2), round(fim, 2)


def motion_cinema(cid, W, work, final, previa, pasta, passo, c, sem, ws, dur, reusar=False):
    import glautin
    try:   # o tempo da legenda vem da medição no vídeo (a legenda do Titeu chega até 1,5 s atrasada; lote 66)
        medidas = json.loads((work / "palavras_final.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        medidas = []
    passo("Glautin (voz do Glauton no começo e no fim)")
    a, b = aparar_outra_voz(sem, medidas or ws, dur)
    if a > 0.05 or b < dur - 0.05:   # apara antes de tudo: o roteiro e a legenda já nascem no vídeo aparado
        aparado = sem.with_name(sem.stem + "_aparado.mov")
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", "{:.3f}".format(a), "-to", "{:.3f}".format(b), "-i", str(sem),
                            "-c:v", "libx264", "-crf", "12", "-preset", "fast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(aparado)],
                           capture_output=True, text=True, timeout=1800)
        if not r.returncode and aparado.exists():
            desloca = lambda l: [dict(w, t=round(float(w["t"]) - a, 3), e=round(float(w["e"]) - a, 3)) for w in l
                                 if a - 0.05 <= float(w["t"]) <= b]
            onde = " e ".join(x for x, ok in (("começo", a > 0.05), ("fim", b < dur - 0.05)) if ok)
            ws, medidas, sem, dur = desloca(ws), desloca(medidas), aparado, b - a
            log("Glautin", cid, "aparado: outra voz no {} (fica {:.2f}–{:.2f} s do corte)".format(onde, a, b))
            reusar = False   # o roteiro antigo foi feito no vídeo sem aparar
    roteiro = work / "glautin_cinema.json"
    try:   # ajuste que não é sobre o motion: os mesmos eventos de antes
        antigo = json.loads(roteiro.read_text(encoding="utf-8")) if reusar else None
    except (OSError, ValueError):
        antigo = None
    if not antigo:
        passo("Glautin (frases, números e telas escuras)")
        fala = "\n".join("{:.1f}: {}".format(b["de"], " ".join(w["w"] for w in b["ws"])) for b in glautin.blocos(ws))
        antigo = json_final(claude(PLANO_CINEMA.format(titulo=c.get("titulo") or "", dur=dur, fala=fala, n=max(3, int(dur / 8))),
                                   W, "sonnet", ao_passo=passo, limite=900))
        roteiro.write_text(json.dumps(antigo, ensure_ascii=False, indent=1), encoding="utf-8")
    plano = {"video": str(sem), "saida": str(W / "saida" / "{}_glautin.mp4".format(cid)), "palavras": ws, "eventos": antigo.get("eventos") or []}
    if medidas:
        plano["palavras_medidas"] = medidas
    try:   # gancho dividido (câmera em cima, b-roll embaixo): o texto fica no painel de cima
        hk = json.loads((work / "plan.json").read_text(encoding="utf-8")).get("hook") or {}
        if hk.get("media") and float(hk.get("duration") or 0) > 0:
            plano["gancho"] = {"ate": float(hk["duration"]), "emenda": 0.6}
    except (OSError, ValueError, TypeError):
        pass
    entrada = work / "glautin_render.json"
    entrada.write_text(json.dumps(plano, ensure_ascii=False), encoding="utf-8")
    passo("Render do Glautin (cinema)")
    r = subprocess.run([sys.executable, str(AQUI / "glautin_cinema.py"), str(entrada)], capture_output=True, text=True, timeout=3600)
    (pasta / "motor.log").open("a").write("\n$ glautin_cinema.py\n{}\n{}\n".format(r.stdout[-1500:], r.stderr[-1500:]))
    saida = Path(plano["saida"])
    if r.returncode or not saida.exists() or saida.stat().st_size < 100000:
        raise Falhou("Glautin: render: " + (r.stderr or r.stdout)[-300:])
    shutil.move(str(final), str(final.with_name(final.stem + "_titeu" + final.suffix)))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(saida), "-c", "copy", str(final)], timeout=600)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                    "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
    log("Glautin (cinema) no", cid + ":", len(plano["eventos"]), "evento(s) de texto")


# ------------------------------------------------------------------------------------------- motion CW-Fluido (23/10/2026)
# Referências do Felipe: câmera em cima e cena ilustrada embaixo + tipografia cinética fluida, na marca da CW.
# O corte é renderizado também SEM legenda; o motor (motion-vox/lib/cwfluido) alterna câmera / tela dividida / motion em
# tela cheia, desenha a legenda do Titeu em todos os momentos e anima as palavras no instante em que são ditas.
def _motor_fluido():
    for r in sorted(HOME.glob(".claude/plugins/marketplaces/*/plugins/cw-cortes/skills/motion-vox/lib/cwfluido/render.py")):
        return r
    return None


PLANO_FLUIDO = """Você é o editor de inserts do corte {cid} (CW Cast), sem ninguém olhando. O corte está PRONTO; você só acrescenta
INSERTS DE CONTEXTO no formato dos cortes do ROI Hunters (referência do Felipe, 24/10/2026): o corpo fica em câmera limpa e,
quando a fala cita uma empresa, marca, pessoa, lugar ou produto ESPECÍFICO, a tela divide (rosto em cima) e embaixo entra uma
FOTO REAL daquilo, com zoom lento. Comparações rápidas entre 2 a 4 empresas viram uma grade com as fotos/logos entrando uma a uma.
Arquivos: {pal} (cada palavra com o instante, em segundos), {fala} (as legendas), vídeo {video} ({dur:.1f} s).
Preencha {saida} (JSON; ele já existe com as chaves de configuração: mantenha-as) com:
- "cenas": 2 a 4 inserts depois de {evitar:.1f} s, cada um de 2 a 4 s, começando no instante em que o nome é dito; entre um e
  outro, pelo menos 4 s de câmera. Os B-ROLLS do corte já ocupam estes trechos: {brolls}. Nenhum insert a menos de 1,5 s deles. Só para coisa ESPECÍFICA citada (iFood, Domino's, Chanel, Nubank, um bairro, uma pessoa).
  · foto:  {{"t0", "t1", "layout": "split", "tipo": "foto", "imagem": "broll/fotos_reais/<arquivo>", "credito": "...", "foco": 0.5}}
  · grade: {{"t0", "t1", "layout": "split", "tipo": "grade", "imagens": [{{"imagem", "t", "credito"}}, ...]}}  (2 a 4)
  A foto vem SÓ da Wikipedia/Wikimedia com licença livre (foto de Google, banco de imagem ou Instagram dá strike):
      python3 {foto_real} "<nome>" --saida broll/fotos_reais [--pessoa]
  Ele devolve JSON com "arquivo", "credito" e "foco" (copie os três). Se não houver foto livre, NÃO faça o insert
  (nunca gere pessoa ou marca real com IA). Antes, veja se já existe em broll/fotos_reais/ (ls).
  A FOTO TEM QUE REPRESENTAR O QUE A FALA QUER DIZER (Felipe: "falou do Mercado Livre e botou o escritório do Mercado Livre").
  Abra cada foto (Read) antes de usar. Prédio, sede ou escritório só se a fala for sobre o lugar; para marca, procure o que
  a pessoa reconhece (o logo, a loja, o produto, o app): tente nomes mais específicos ("Mercado Livre logo", "iFood",
  "Domino's Pizza loja", "pizza", "aeroporto de Guarulhos"). Se nenhuma servir, sem insert.
- Nada de motion, ilustração, cartela, tag ou balão: o formato é jornalístico e limpo.
Depois confira: rode
  python3 {motor} {saida} {video} {quadros} --quadros <o meio de cada insert>
e abra {quadros}/folha.jpg (foto certa? enquadramento bom? nada cortado?). Ajuste e confira de novo (no máximo 2 voltas).
NENHUMA IMAGEM SE REPETE (regra do time): cada insert com uma imagem diferente, e é proibido usar arquivo que já entrou em outro corte
(proibidos: {proibidos}); imagem repetida é tirada automaticamente.
NÃO renderize o vídeo (é automático). Responda APENAS com JSON: {{"ok": true, "inserts": n, "notas": "uma linha"}}"""


PLANO_CANAL2 = """Você é o editor de motion do corte {cid} do SEGUNDO CANAL do CW Cast, sem ninguém olhando. O corte está PRONTO
(enquadramento e cortes); o motor desenha a legenda pequena (o tempo todo), o gancho em caixas brancas e o que você planejar. É uma
edição BÁSICA e diferente da oficial: a pessoa falando com a legenda e, em alguns momentos, B-ROLL em tela.
SEM FRASES ANIMADAS (Felipe, 31/10/2026: nada de frase grande com palavra verde): nenhuma cena "tipo": "frase".
Arquivos: {pal} (cada palavra com o instante, em segundos), {fala} (a fala por blocos), vídeo {video} ({dur:.1f} s).
Preencha {saida} (JSON; ele já existe com as chaves de configuração: mantenha-as) com "cenas": [...] depois de {evitar:.1f} s:
- {n_broll} B-ROLLS (UM A CADA ~12 s de corte, sem buraco de mais de 16 s sem imagem), de 1,5 a 3 s cada, nos momentos em que a
  fala descreve algo que dá para MOSTRAR (cozinha cheia, motoboy saindo, cliente pedindo no celular, dinheiro, fila, embalagem...).
  Entre um b-roll e outro, pelo menos 4 s de pessoa falando; nunca cubra a frase mais forte do corte (o rosto vende) e, somados,
  no máximo 40% do corte.
  · cena genérica = FILMAGEM REAL (vídeo): {videos}
    {{"t0", "t1", "tipo": "video", "imagem": "<o mp4 baixado>", "credito": "<crédito>"}}
  · coisa/marca/lugar/pessoa ESPECÍFICA citada = FOTO: python3 {imagem_web} "<busca curta e específica>" --saida broll/web
    (traz da internet, com o crédito; ABRA a imagem com Read antes de usar: se vier errada ou genérica, tente --origem wikipedia
    ou --origem web, ou troque a busca. Logo, loja, produto ou app reconhecível > prédio/escritório.)
    {{"t0", "t1", "layout": "full", "tipo": "foto", "imagem": "<caminho>", "credito": "<crédito>"}}
  · só se o banco não tiver nada que sirva para uma cena genérica: {banco}python3 {objeto3d} "<cena em inglês>" --foto --slug <slug> --banco broll/ia
    (Higgsfield; nunca marca ou pessoa real; nunca tela de celular/notebook com texto, a IA escreve letras sem sentido) como "tipo": "foto".
  Copie "arquivo" e "credito" do JSON que o comando devolve. Comece cada b-roll no começo da palavra que ele ilustra.
Depois confira: rode
  python3 {motor} {saida} {video} {quadros} --quadros <o meio de cada cena>
e abra {quadros}/folha.jpg (o b-roll mostra o que a fala diz? legenda legível?). Ajuste e confira de novo (no máximo 2 voltas).
{fora}NADA SE REPETE (regra do time): cada b-roll diferente, e é proibido usar arquivo que já entrou em outro corte
(proibidos: {proibidos}); repetido é tirado automaticamente.
NÃO renderize o vídeo (é automático). Responda APENAS com JSON: {{"ok": true, "cenas": n, "notas": "uma linha"}}"""

FORA_CANAL2 = """PESSOA ERRADA NA TELA (medido pela voz + rosto): nestes trechos a imagem mostra quem está OUVINDO, não quem fala: {lista}.
Cubra CADA trecho inteiro com FOTO em tela cheia ("tipo": "foto", "layout": "full"; uma ou mais fotos coladas de até 4 s cada, ligadas
ao que é dito ali). Vídeo de b-roll aqui não serve: ele ocupa só metade da tela e a pessoa errada continua embaixo. Estes trechos vêm
PRIMEIRO e ficam FORA da conta dos b-rolls e dos 40% (a regra dos 4 s entre um e outro também não vale entre estas fotos).
"""


COMPLETA_CANAL2 = """No motion do corte {cid} (segundo canal), estes trechos ficaram MAIS DE 12 s sem nenhuma imagem: {janelas}.
Acrescente em {saida} (mantenha tudo o que já está lá) UM b-roll em cada trecho, de 1,5 a 3 s, começando na palavra que ele ilustra
(tempos em {pal}; fala em {fala}), a pelo menos 4 s das cenas vizinhas:
  · cena genérica = FILMAGEM REAL (vídeo): {videos}   {{"t0", "t1", "tipo": "video", "imagem": "<o mp4>", "credito": "<crédito>"}}
  · coisa/marca/lugar específico = FOTO: python3 {imagem_web} "<busca curta>" --saida broll/web
    {{"t0", "t1", "layout": "full", "tipo": "foto", "imagem": "<caminho>", "credito": "<crédito>"}} (abra a imagem antes de usar)
Se a fala daquele trecho não tiver nada que dê para mostrar, deixe sem. Nada repetido (proibidos: {proibidos}).
NÃO renderize. Responda APENAS com JSON: {{"ok": true, "acrescentadas": n}}"""


TROCA_MOTION = """No motion do corte {cid}, o editor pediu para TROCAR a imagem nestes momentos (tempo do vídeo: o que ele quer ver):
{lista}
A imagem antiga desses momentos já saiu de {saida}. Acrescente em {saida} (mantenha tudo o que já está lá) UMA cena em cada momento,
começando no início da palavra mais perto (tempos em {pal}; fala em {fala}), de 2 a 4 s, sem encostar nas cenas vizinhas,
mostrando EXATAMENTE o que o editor pediu (ele vai conferir):
  · coisa/marca/lugar/pessoa específica = FOTO: python3 {foto_real} "<nome>" --saida broll/fotos_reais [--pessoa]
    (licença livre; copie "arquivo", "credito" e "foco")  {{"t0", "t1", "layout": "{layout}", "tipo": "foto", "imagem": "<arquivo>", "credito": "...", "foco": 0.5}}
    se não houver foto livre: python3 {imagem_web} "<busca curta>" --saida broll/web (logo, loja, produto ou app reconhecível)
  · cena genérica (motoboy, cozinha, cliente, balcão, dono bravo...) = FILMAGEM REAL (vídeo): {videos}
    {{"t0", "t1", "layout": "{layout}", "tipo": "video", "imagem": "<o mp4>", "credito": "<crédito>"}}
Abra cada imagem (Read) antes de usar: tem que mostrar o pedido. Se nada servir, não ponha e diga nas notas. Nada repetido
(proibidos: {proibidos}). Confira: python3 {motor} {saida} {video} {quadros} --quadros <o meio de cada cena nova> e abra
{quadros}/folha.jpg. NÃO renderize. Responda APENAS com JSON: {{"ok": true, "trocadas": n, "notas": "uma linha"}}"""


def registrar_recusadas(work, c, lote):
    """(1.84.0) Banco de imagens: a imagem que o time mandou trocar ou tirar vira recusada (nenhum corte usa de novo)."""
    try:
        pl = json.loads((Path(work) / "plan.json").read_text(encoding="utf-8"))
        try:
            cenas = json.loads((Path(work) / "cenas_fluido.json").read_text(encoding="utf-8")).get("cenas") or []
        except (OSError, ValueError):
            cenas = []
        vis = [(Path(str(b.get("file") or "")).name, float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0)) for b in pl.get("broll") or []]
        vis += [(Path(str(x.get("imagem") or "")).name, float(x.get("t0") or 0), float(x.get("t1") or x.get("t0") or 0)) for x in cenas if x.get("imagem")]
        tema = lambda n: re.sub(r"^(pixabay|pexels|pxb|web|ia|gancho)_|_(vert_)?(pxb|pexels)?\d+$", "", Path(n).stem).replace("_", " ").strip()[:120]
        for o in c.get("edicoes") or []:
            nomes = []
            if o.get("tipo") in ("momento_trocar", "momento_remover") and o.get("t") is not None:
                nomes = [n for n, a, b in vis if n and a - 0.6 <= float(o["t"]) <= b + 0.6]
            elif o.get("tipo") == "foto_gancho":
                nomes = [Path(str((pl.get("hook") or {}).get("media") or "")).name]
            for n in [x for x in nomes if x]:
                srv("imagem", nome=n, tema=tema(n), status="recusada", corte=c["id"], linha=lote.get("linha"),
                    motivo=("pediram: " + o["nota"]) if o.get("nota") else ("tirada" if o.get("tipo") == "momento_remover" else "trocada"))
        _RECUSADAS["ts"] = 0
    except Exception as e:
        log("banco de imagens (recusadas) do corte", c.get("id"), ":", e)


def registrar_aprovadas(work, c, linha):
    """(1.84.0) Banco de imagens: as imagens do corte aprovado ficam como referência do que o time aceita para cada tema."""
    try:
        pl = json.loads((Path(work) / "plan.json").read_text(encoding="utf-8"))
        try:
            cenas = json.loads((Path(work) / "cenas_fluido.json").read_text(encoding="utf-8")).get("cenas") or []
        except (OSError, ValueError):
            cenas = []
        nomes = [Path(str(b.get("file") or "")).name for b in pl.get("broll") or []] + [Path(str((pl.get("hook") or {}).get("media") or "")).name]
        nomes += [Path(str(x.get("imagem") or "")).name for x in cenas if x.get("imagem")]
        for n in {x for x in nomes if x}:
            srv("imagem", nome=n, tema=re.sub(r"^(pixabay|pexels|pxb|web|ia|gancho)_|_(vert_)?(pxb|pexels)?\d+$", "", Path(n).stem).replace("_", " ").strip()[:120],
                status="aprovada", corte=c["id"], linha=linha)
    except Exception as e:
        log("banco de imagens (aprovadas) do corte", c.get("id"), ":", e)


def cenas_a_trocar(work, ops):
    """(1.83.0) "Trocar momento" que cai numa foto do motion (cenas_fluido.json): antes ia para a IA do plano, que só mexe no
    b-roll, e o ajuste reaproveitava o motion antigo; a foto nunca mudava (cortes 263, 391, 630). Devolve as trocas do motion."""
    try:
        cenas = json.loads((Path(work) / "cenas_fluido.json").read_text(encoding="utf-8")).get("cenas") or []
    except (OSError, ValueError):
        return []
    return [{"t": float(o["t"]), "nota": (o.get("nota") or "").strip(), "op": o} for o in ops or []
            if o.get("tipo") == "momento_trocar" and o.get("t") is not None
            and any(float(x.get("t0") or 0) - 0.6 <= float(o["t"]) <= float(x.get("t1") or x.get("t0") or 0) + 0.6 for x in cenas)]


def _buracos_canal2(cenas, evitar, dur, maximo=16.0):
    """Trechos do corte (depois do gancho e antes dos 2 s finais) com mais de 16 s sem nenhuma imagem do motion (era 12 s até
    09/11/2026: o time tirava momentos de quase todo corte)."""
    try:
        cs = sorted((float(c.get("t0") or 0), float(c.get("t1") or c.get("t0") or 0))
                    for c in json.loads(cenas.read_text(encoding="utf-8")).get("cenas") or [])
    except (OSError, ValueError):
        return []
    fim, t, res = dur - 2.0, evitar, []
    for a, b in cs + [(fim, fim)]:
        if a - t > maximo:
            res.append((round(t, 1), round(min(a, fim), 1)))
        t = max(t, b)
    return res


def formato_canal2(estilo):
    """Estilo do segundo canal (marca na receita: "FORMATO: CANAL 2")."""
    return "formato: canal 2" in ((estilo or {}).get("receita") or "").lower()


def formato_dark(estilo):
    """Estilo do canal dark do Breu (marca na receita: "FORMATO: DARK"): motor Dark-01 · Noir Motion (scripts/dark01.py)."""
    return "formato: dark" in ((estilo or {}).get("receita") or "").lower()


def formato_nanquim(estilo):
    """Estilo do Nanquim (marca na receita: "FORMATO: NANQUIM"): cortes reflexivos P&B, motor scripts/nanquim.py."""
    return "formato: nanquim" in ((estilo or {}).get("receita") or "").lower()


def formato_glautin(estilo):
    """Estilo do Glautin (marca na receita: "FORMATO: GLAUTIN"): cortes do Glauton (CEO) para o perfil pessoal dele, modelo
    Editorial (scripts/glautin.py desenha título, legenda, palavra-chave, nome e cartão de número sobre o corte do Titeu)."""
    return "formato: glautin" in ((estilo or {}).get("receita") or "").lower()


def glautin_cinema(estilo):
    """Glautin no estilo Cinema escuro (glautin_cinema.py, 17/11/2026): foi o padrão até 18/11; hoje só com "MOTION: CINEMA"."""
    return formato_glautin(estilo) and "motion: cinema" in ((estilo or {}).get("receita") or "").lower()


def glautin_titeu(estilo):
    """Glautin no padrão do Titeu (18/11/2026, o padrão): o Glauton não gostou do cinema escuro e o Felipe decidiu ficar no corte
    do Titeu como ele é (b-roll e manchete no gancho, legenda do Titeu, b-roll de apoio a cada 12 s), sem nada desenhado por
    cima e sem marca (logo, CTA e tela de ênfase saem no sem_logo). Os outros modelos voltam com "MOTION: ..." na receita."""
    return formato_glautin(estilo) and "motion: " not in ((estilo or {}).get("receita") or "").lower()


def glautin_editorial(estilo):
    """Glautin no modelo Editorial (glautin.py, 16/11/2026). Desde o mesmo dia o padrão é o visual dos cortes de referência do
    Felipe (Downloads › Cortes Glauton: headline na caixa roxa, legenda branca curta, b-roll no gancho) com o motion da marca
    (timeu01); o Editorial só volta com "MOTION: EDITORIAL" na receita."""
    return formato_glautin(estilo) and "motion: editorial" in ((estilo or {}).get("receita") or "").lower()


def formato_02(estilo):
    """O estilo escolhido no pedido é o "Padrão #02"? (marca na receita: "FORMATO: PADRÃO #02")."""
    return "formato: padrão #02" in ((estilo or {}).get("receita") or "").lower()


def cortar_receita(rec, n):
    """Encurta a receita sem perder os APRENDIZADOS do time (ficam no fim e eram os primeiros a sumir no corte)."""
    if len(rec) <= n:
        return rec
    i = max(rec.find("## APRENDIZADOS"), rec.find("APRENDIZADOS DO EDITOR"))   # receita() troca o título por este
    if i < 0:
        return rec[:n]
    apr = rec[i:i + 3500]
    return rec[:max(0, n - len(apr) - 2)] + "\n\n" + apr


def arroba_do_estilo(estilo):
    """@ do canal, da linha "ARROBA: @perfil" na receita do estilo (o motor desenha embaixo da legenda)."""
    m = re.search(r"(?im)^\s*ARROBA:\s*(@[\w.]+)", (estilo or {}).get("receita") or "")
    return m.group(1) if m else ""


def _fora_canal2(work):
    """Os trechos de quem_fala.json (close de quem não fala) para o motion do Canal 2 cobrir com foto em tela cheia."""
    try:
        fora = json.loads((work / "quem_fala.json").read_text(encoding="utf-8")).get("fora") or []
    except (OSError, ValueError):
        return ""
    return FORA_CANAL2.format(lista=", ".join("{:.1f}–{:.1f} s".format(a, b) for a, b in fora)) if fora else ""


def motion_fluido(cid, W, work, final, previa, pasta, passo, lote, plan_hook=0.0, tema="roi", arroba="", reusar=False, trocar=None):
    motor = _motor_fluido()
    if not motor or not final.exists() or not (work / "captions.ass").exists():
        return
    lib = motor.parent
    try:
        passo("Motion (versão sem legenda)")
        r = subprocess.run([sys.executable, str(lib / "sem_legenda.py"), cid], cwd=str(W), capture_output=True, text=True, timeout=2400,
                           env=dict(os.environ, CW_SEM_TEXTO="1" if tema == "canal2" else "0"))
        (pasta / "motor.log").open("a").write("\n$ sem legenda\n{}\n{}\n".format(r.stdout[-1500:], r.stderr[-1500:]))
        sem = W / "saida" / "{}_sem_legenda.mov".format(cid)
        if r.returncode or not sem.exists():
            raise RuntimeError("render sem legenda: " + (r.stderr or r.stdout)[-300:])
        passo("Motion (tempo de cada palavra)")
        r = subprocess.run([sys.executable, str(lib / "palavras.py"), str(sem), str(work / "palavras_final.json")],
                           cwd=str(work), capture_output=True, text=True, timeout=900)
        if r.returncode:
            raise RuntimeError("palavras: " + (r.stderr or r.stdout)[-300:])
        fala = fala_do_ass(work / "captions_final.ass")
        (work / "fala_final.txt").write_text("\n".join("{:.2f}-{:.2f} | {}".format(*x) for x in fala), encoding="utf-8")
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(sem)],
                                   capture_output=True, text=True).stdout.strip() or 0)
        evitar = max(4.0, float(plan_hook or 0) + 0.5)
        cenas, quadros = work / "cenas_fluido.json", work / "quadros_fluido"
        try:   # ajuste que não é sobre o motion: as mesmas imagens e frases de antes (o time já aprovou)
            antigas = json.loads(cenas.read_text(encoding="utf-8")).get("cenas") if reusar else None
        except (OSError, ValueError):
            antigas = None
        cfg = {"palavras": "palavras_final.json", "legendas_ass": "captions_final.ass", "evitar_ate": evitar, "cenas": [], "cartelas": []}
        if tema == "canal2":   # o motor desenha a legenda e o gancho do Canal 2 (o vídeo veio sem nenhum texto)
            plano = json.loads((work / "plan.json").read_text(encoding="utf-8"))
            cfg.update(tema="canal2", headline=(plano.get("headline") or ""), gancho_ate=max(3.0, float(plan_hook or 4.0)), legendas_ass="",
                       arroba=arroba, _logo=[])   # o render já sai sem o logo do CW Cast: nada para borrar (o borrão aparecia na câmera)
            if not arroba:
                log("motion do", cid, "sem @: falta a linha \"ARROBA: @perfil\" na receita do estilo")
        cenas.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        (W / "broll" / "fotos_reais").mkdir(parents=True, exist_ok=True)
        higgs = higgs_do_lote(lote)
        (W / "broll" / "web").mkdir(parents=True, exist_ok=True); (W / "broll" / "ia").mkdir(parents=True, exist_ok=True)
        modelo_prompt = PLANO_CANAL2 if tema == "canal2" else PLANO_FLUIDO
        if antigas is not None:   # lista vazia também vale: o time tirou a única foto, não é para planejar de novo
            passo("Motion (mesmas cenas de antes)")
            if trocar:   # só as fotos que o editor mandou trocar saem e voltam novas; o resto fica igual
                antigas = [x for x in antigas if not any(float(x.get("t0") or 0) - 0.6 <= t["t"] <= float(x.get("t1") or x.get("t0") or 0) + 0.6 for t in trocar)]
            cenas.write_text(json.dumps(dict(cfg, cenas=antigas), ensure_ascii=False), encoding="utf-8")
            if trocar:
                passo("Motion (trocando a imagem pedida)")
                claude(TROCA_MOTION.format(cid=cid, saida=cenas, pal=work / "palavras_final.json", fala=work / "fala_final.txt",
                                           lista="\n".join("- {}: {}".format(_mm(t["t"]), t["nota"] or "outra imagem que combine com a fala") for t in trocar),
                                           layout="full" if tema == "canal2" else "split", foto_real=lib.parent.parent / "scripts" / "foto_real.py",
                                           imagem_web=lib / "imagem_web.py", videos=videos_banco(), motor=motor, video=sem, quadros=quadros,
                                           proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum"),
                       W, "sonnet", ao_passo=passo, limite=900, higgs=higgs, higgs_lote=lote["id"])
        else:
            passo("Motion (planejando as cenas)")
        if antigas is None: claude(modelo_prompt.format(cid=cid, pal=work / "palavras_final.json", fala=work / "fala_final.txt", video=sem, dur=dur,
                                   saida=cenas, evitar=evitar, objeto3d=lib / "objeto3d.py", motor=motor, quadros=quadros,
                                   catalogo=lib / "infografico.py", foto_real=lib.parent.parent / "scripts" / "foto_real.py",
                                   imagem_web=lib / "imagem_web.py", banco=foto_banco(), videos=videos_banco(), proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum",
                                   fora=_fora_canal2(work) if tema == "canal2" else "", n_broll=max(3, round((dur - evitar) / 12)),
                                   brolls=", ".join("{:.1f}–{:.1f} s".format(float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0))
                                                    for b, _ in _broll_do_plano(work / "plan.json", W)) or "nenhum"),
               W, "sonnet", ao_passo=passo, limite=1500, higgs=higgs, higgs_lote=lote["id"])
        buracos = _buracos_canal2(cenas, evitar, dur) if tema == "canal2" and antigas is None else []
        if buracos:   # Zeca: imagem no ritmo (uma a cada ~12 s); uma rodada para completar os buracos (Felipe, 05/11/2026)
            log("motion do", cid, "sem imagem em:", buracos)
            passo("Motion (completando as imagens)")
            claude(COMPLETA_CANAL2.format(cid=cid, saida=cenas, fala=work / "fala_final.txt", pal=work / "palavras_final.json",
                                          janelas=", ".join("{:.1f}–{:.1f} s".format(a, b) for a, b in buracos),
                                          imagem_web=lib / "imagem_web.py", videos=videos_banco(),
                                          proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum"),
                   W, "sonnet", ao_passo=passo, limite=900, higgs=higgs, higgs_lote=lote["id"])
        doc = json.loads(cenas.read_text(encoding="utf-8"))
        doc.update({k: v for k, v in cfg.items() if k != "cenas"})   # cartelas ficam vazias (Felipe, 24/10: sem a tag de tema)
        doc.pop("tag", None)   # Felipe: a headline no meio, não a tag em cima
        vazios = decisoes_editor(work).get("sem_visual") or []   # trecho que o editor esvaziou na Central fica sem imagem
        doc["cenas"] = [c for c in doc.get("cenas") or [] if float(c.get("t0", 0)) >= evitar
                        and not (tema == "canal2" and c.get("tipo") == "frase")   # Canal 2 sem frases (Felipe, 31/10/2026)
                        and not _cruza(vazios, float(c.get("t0") or 0), float(c.get("t1") or c.get("t0") or 0))]
        cenas.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        if antigas is None:
            doc["cenas"] = sem_imagem_repetida(cenas, W, cid)   # regra do time: imagem nenhuma se repete (no corte nem entre cortes)
        # sem insert o corte passa pelo motor do mesmo jeito: transições, SFX e sem a tela de ênfase (formato padrão)
        creditos = sorted({f.get("credito") for c in doc["cenas"] for f in ([c] + list(c.get("imagens") or []))
                           if f.get("credito") and not re.search(r"CC0|dom[ií]nio p[uú]blico|public domain", f["credito"], re.I)})   # CC0 não exige crédito
        creditos = [re.sub(r"^Foto:\s*", "", x) for x in creditos]
        creditos = [re.sub(r"^Imagem:\s*", "", x) for x in creditos]
        (work / "creditos.txt").write_text(("Imagens: " + "; ".join(creditos)) if creditos else "", encoding="utf-8")
        cenas.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        passo("Motion (render)")
        saida = work / "{}_fluido.mov".format(cid)
        r = subprocess.run([sys.executable, str(motor), str(cenas), str(sem), str(saida)], cwd=str(work), capture_output=True, text=True, timeout=3600)
        (pasta / "motor.log").open("a").write("\n$ motion cw-fluido\n{}\n{}\n".format(r.stdout[-2000:], r.stderr[-2000:]))
        if r.returncode or not saida.exists() or saida.stat().st_size < 100000:
            raise RuntimeError((r.stderr or r.stdout)[-300:])
        shutil.move(str(final), str(final.with_name(final.stem + "_sem_motion" + final.suffix)))
        shutil.move(str(saida), str(final))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                        "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
        log("motion CW-Fluido no", cid + ":", len(doc["cenas"]), "cena(s)")
    except Exception as e:
        log("motion CW-Fluido no", cid, "ficou de fora:", str(e)[-300:])


def produzir_timeu(c, lote, ep, W, pasta, passo, higgs, janelas="", estilo=None):
    """Roteiro do Timeu como programa. Devolve (final, previa). Levanta Falhou se um passo mecânico quebrar."""
    cid = "l{}c{:02d}".format(lote["id"], c["ordem"])
    bruto = next((BASE / str(ep["id"])).glob("bruto.*"))
    # referências do estilo: as da pasta de trabalho (com os arquivos trocados pela versão) ou as da skill instalada
    ref = next((r for r in (W / "references", HOME / ".claude" / "skills" / ("cw-estilo-" + ((estilo or {}).get("slug") or "")) / "references")
                if r.is_dir()), HOME / ".claude" / "skills" / "cw-estilo-cw-cast-timeu" / "references")
    env = dict(os.environ, PATH="/usr/local/bin:" + os.environ.get("PATH", ""))
    epj = W / "work" / "eps" / "ep" / "episodio.json"
    if not (formato_dark(estilo) or formato_nanquim(estilo)):   # Breu e Nanquim usam o vídeo do episódio inteiro: sem mapa de câmeras
        preparar_episodio_estilo(ep, W, janelas, passo)

    def rodar(nome, args, ok=(0,), tempo=900):
        passo(nome)
        r = subprocess.run([sys.executable, "-I"] + [str(a) for a in args], cwd=str(W), env=env, capture_output=True, text=True, timeout=tempo)
        (pasta / "motor.log").open("a").write("\n$ {}\n{}\n{}\n".format(" ".join(str(a) for a in args), r.stdout[-3000:], r.stderr[-2000:]))
        if r.returncode not in ok:
            raise Falhou("{}: {}".format(nome, (r.stderr or r.stdout)[-400:]))
        return r.stdout

    def regravar_graves():   # depois de uma correção que renderiza de novo: o aviso de defeito vale para o vídeo que sai
        rodar("Revisão técnica", ["tools/gates.py", "work/{}/plan.json".format(cid), "--root", ".", "--video", "saida/{}_rascunho.mp4".format(cid),
                                  "--json", "work/{}/gates.json".format(cid), "--replay"], ok=(0, 1, 2))
        try:
            g = json.loads((work / "gates.json").read_text())
        except (OSError, ValueError):
            g = {}
        gr = [x.get("msg") or "" for x in g.get("gates") or [] if x.get("status") == "FAIL" and QC_GRAVE.search(x.get("msg") or "")]
        if gr:
            (work / "qc_grave.json").write_text(json.dumps(gr, ensure_ascii=False), encoding="utf-8")
        else:
            (work / "qc_grave.json").unlink(missing_ok=True)

    work = W / "work" / cid
    plan = work / "plan.json"
    (work / "conferencia.json").unlink(missing_ok=True)   # o resultado da conferência é desta rodada
    (work / "qc_grave.json").unlink(missing_ok=True)
    novo_enq = enquadramento_novo(lote, estilo)
    ini, fim = float(c["inicio"]), float(c["fim"])
    if not c.get("ajuste") or "corte" in areas_do_ajuste(itens_ajuste(c.get("ajuste"))):
        novo_fim = fim_da_frase(ep["id"], fim, inicio=ini)
        novo_fim, nota_audio = fim_no_silencio(ep["id"], novo_fim)   # o tempo da transcrição erra: o fim vai para o silêncio do áudio
        if nota_audio:
            log("corte", cid, ":", nota_audio)
        if abs(novo_fim - fim) > 0.05:
            log("corte", cid, "termina no fim da frase:", fim, "→", novo_fim)
            fim = novo_fim
    if formato_dark(estilo):
        return produzir_dark(c, ep, W, cid, bruto, ini, fim, pasta, passo, rodar, estilo)
    if formato_nanquim(estilo):
        return produzir_nanquim(c, ep, W, cid, bruto, ini, fim, pasta, passo, rodar, estilo)
    if formato_canal2(estilo) and not c.get("ajuste") and not estilo.get("teste"):   # Zeca: quem fala aparece? (antes de gastar Claude e render)
        passo("Quem fala aparece na imagem?")
        fora = checar_falante(bruto, ini, fim)
        if fora is not None and fora >= FORA_TUDO:
            raise SemFalante("Não produzido: quem fala não aparece na imagem em {:.0%} do trecho (o vídeo do episódio mostra só quem "
                             "ouve). Escolha outro trecho ou peça o ajuste dizendo como cobrir.".format(fora))
    trava, pedidos_pessoa, entendido, nao_deu = None, [], "", ""
    if c.get("ajuste") and plan.exists():
        itens = itens_das_edicoes(c.get("edicoes")) if c.get("edicoes") else itens_ajuste(c["ajuste"])
        partir_da_versao(c, work)
        trava = Trava(work, itens)   # o que não foi pedido fica como está
        pedidos_pessoa = papeis_pedidos(trava.itens)   # "quem fala é o host": vira alvo do recorte, sem passar pelo Claude
        if pedidos_pessoa and "enquadramento" not in trava.areas:
            trava.areas.add("enquadramento")
            trava.livres = chaves_livres(trava.areas)
        entendido = texto_entendido(trava.itens, pedidos_pessoa)
        passo("Pedido entendido: " + entendido[:200])
        log("ajuste do", cid, "áreas:", ",".join(sorted(trava.areas)), "· entendido:", entendido)
        fim_cedo = any(re.search(r"ainda (fosse|ia|iria) falar|ia falar|cortou (o que|a fala|o final|no meio)|faltou o final|terminou antes|"
                                 r"finalizou como|acabou (antes|do nada|no meio)|fim (ficou )?cortad", i["pedido"], re.I) for i in trava.itens)
        if "corte" in trava.areas and fim_cedo:   # "o final cortou o que ia falar": vai até a próxima frase fechar (antes nada mudava; cortes 47 e 69)
            try:
                rg = [[float(x), float(y)] for x, y in json.loads((work / "transcript.json").read_text(encoding="utf-8")).get("ranges") or []]
            except (OSError, ValueError, TypeError):
                rg = []
            novo = fim_da_frase(ep["id"], rg[-1][1], teto=10.0, inicio=rg[0][0], emenda=True) if rg else None
            if novo:
                novo = fim_no_silencio(ep["id"], novo)[0]
            if novo and novo > rg[-1][1] + 0.1:
                log("ajuste do", cid, ": fim levado ao fim da frase", round(rg[-1][1], 2), "→", round(novo, 2))
                rg[-1][1] = novo
                rodar("Transcrição do trecho", ["scripts/transcribe.py", "--src", bruto, "--ranges", ",".join("{}-{}".format(mmss_t(x), mmss_t(y)) for x, y in rg),
                                                "--out", "work/" + cid, "--cut-silence", "0.8", "--cut-gaps", "0", "--keep-pause", "0.24",
                                                "--prompt", PROMPT_WHISPER, "--no-snap-edges"], tempo=1200)
    if trava and trava.livres is not None and "enquadramento" not in trava.areas:
        rodar("Pontas e emendas", ["scripts/alinhar_frames.py", cid], ok=(0, 1))
    elif c.get("ajuste") and plan.exists():
        # ajuste: parte do plano que já existe, mas refaz os planos de câmera pelo mapa ATUAL do episódio
        # (cortes feitos antes do mapa ficaram com uma câmera só e o recorte errado nas trocas)
        passo("Enquadramento pelo mapa de câmeras")
        sys.path.insert(0, str(W / "tools"))
        try:
            import plano_rascunho
            pl = json.loads(plan.read_text(encoding="utf-8"))
            tr = json.loads((work / "transcript.json").read_text(encoding="utf-8"))
            shots = plano_rascunho.montar_shots([(float(x), float(y)) for x, y in tr["ranges"]], json.loads(epj.read_text(encoding="utf-8")), [])
            pl["_base_shots"], pl["shots"] = [dict(x) for x in shots], [dict(x) for x in shots]
            plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            (pasta / "motor.log").open("a").write("\nenquadramento do ajuste: {}\n".format(e))
        finally:
            sys.path.remove(str(W / "tools"))
        rodar("Pontas e emendas", ["scripts/alinhar_frames.py", cid], ok=(0, 1))
    else:
        if work.exists():   # tentativa anterior: guarda e começa limpo
            shutil.move(str(work), str(W / "work" / "{}_antigo_{}".format(cid, int(time.time()))))
        work.mkdir(parents=True)
        ficha = W / "work" / "eps" / "ep" / "ficha_{}".format(cid)
        if not ficha.with_suffix(".json").exists():
            (work / "propostas.json").write_text(json.dumps([{"id": cid, "ranges": "{}-{}".format(mmss_t(ini), mmss_t(fim)),
                "headline": c["titulo"][:64], "foto": c.get("gancho") or c["titulo"], "motivo": c.get("motivo") or ""}], ensure_ascii=False))
            rodar("Ficha do corte", ["tools/ficha_corte.py", "--episodio", epj, "--propostas", work / "propostas.json", "--out", ficha])
            rodar("Ficha do corte", ["tools/ficha_corte.py", "--aprovar", "humano:conferencia-na-central", "--ficha", ficha.with_suffix(".json")])
        ranges = "{}-{}".format(mmss_t(ini), mmss_t(fim))
        saida = rodar("Pontas no vale do som", ["tools/pontas.py", "--src", bruto, "--ranges", ranges], ok=(0, 1))
        linha = next((l for l in saida.splitlines() if l.startswith("RANGES:")), "")
        sug = linha.split(":", 1)[1].strip() if linha else ""
        medido = bool(sug) and not re.search(r"^FAIL", saida, re.M)   # alguma ponta sem vale: deixa o transcribe ajustar sozinho
        rodar("Transcrição do trecho", ["scripts/transcribe.py", "--src", bruto, "--ranges", sug if medido else ranges, "--out", "work/" + cid,
                                        "--cut-silence", "0.8", "--cut-gaps", "0", "--keep-pause", "0.24", "--prompt", PROMPT_WHISPER]
                                       + (["--no-snap-edges"] if medido else []), tempo=1200)   # a legenda sai do jeito que se fala (tá, pra, né)
        base = ["tools/plano_rascunho.py", "--ficha", ficha.with_suffix(".json"), "--corte", cid, "--episodio", epj, "--transcript", "work/{}/transcript.json".format(cid), "--root", "."]
        rodar("Plano do corte", base)
        rodar("Pontas e emendas", ["scripts/refinar_inicios.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
        rodar("Pontas e emendas", ["scripts/encaixar_voz.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
        rodar("Pontas e emendas", ["scripts/alinhar_frames.py", cid], ok=(0, 1))
        rodar("Enquadramento", base + ["--atualizar-shots"], ok=(0, 1))
        try:   # (1.87.1) a última palavra de cada trecho vai até onde a voz acaba (a legenda não sai antes da fala)
            esticadas = esticar_ultima_palavra(work / "transcript.json", bruto)
            if esticadas:
                (pasta / "motor.log").open("a").write("\nlegenda: {} palavra(s) do fim de trecho esticadas até o fim da voz\n".format(esticadas))
        except Exception as e:
            (pasta / "motor.log").open("a").write("\nesticar última palavra: {}\n".format(e))
        # revisor de legendas (padrão em todo corte): dicionário do time + IA barata conferem marcas, nomes e termos
        rodar("Revisão das legendas", [AQUI / "legendas.py", "revisar", "work/{}/transcript.json".format(cid),
                                       "--contexto", "{} · corte \"{}\"".format(ep["nome"], c["titulo"])], ok=(0, 1), tempo=300)
    # a única chamada do Claude: as decisões editoriais
    foto = ("se ainda não for arquivo, " + foto_banco() + "gere UMA imagem no Higgsfield (cw-studios › gerar; foto realista, horizontal, sem texto) a partir da descrição; salve em work/{}/ com nome novo e use esse caminho. "
            "Nunca tela de celular/notebook com texto, número ou gráfico (a IA escreve letras sem sentido): mostre a pessoa e a reação, com a tela de costas.".format(cid)
            if higgs else "use uma foto de assets/ganchos que combine com a descrição; se nenhuma servir, deixe a descrição e diga nas notas.")
    prints = baixar_prints(c, pasta) if c.get("ajuste") else []
    broll = ("RITMO (regra do Felipe, 28/10/2026; de 10 para 12 s em 09/11/2026, o time tirava ~2 momentos por corte): um MOMENTO VISUAL "
             "a cada 12 s depois do gancho (corte de 50 s = 4 momentos), um em cada janela de 12 s, nunca dois na mesma janela. Momento visual = b-roll de VÍDEO de 1,5–3 s na fala que cita algo mostrável, ou P&B (\"bw\": true no shot) numa frase "
             "de impacto. O código confere janela por janela antes do render. "
             + REGRAS_BROLL.format(pexels=_pexels(), bib=BIBLIOTECA_CW, proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum")
             + " Ponha em plan.json \"broll\": [{\"file\": \"broll/arquivo.mp4\", \"start\": s, \"dur\": s, \"mode\": \"full\"}] "
             "(\"file\" é sempre o caminho em texto). Nunca tape o rosto num momento de emoção."
             ) if higgs else "b-roll só se houver VÍDEO bom em broll/ que nunca foi usado em outro corte (sem b-roll é melhor que genérico ou repetido)."
    if formato_canal2(estilo):   # Canal 2: as imagens entram depois, no motion do Zeca (b-roll do Titeu aqui sai cortado no reenquadramento)
        broll = 'SEM b-roll neste formato: deixe "broll": [] (as imagens entram depois, no motion do Zeca).'
    rec =receita(estilo, "CORTE") if (estilo or {}).get("receita") else ""
    instrucoes = ("INSTRUÇÕES DA VERSÃO DO ESTILO (valem acima das regras gerais acima):\n" + cortar_receita(rec, 30000) + "\n") if rec else ""
    edicoes_ia = None
    trocas_motion = cenas_a_trocar(work, c.get("edicoes")) if trava else []   # foto do motion: troca no motion, não no plano
    registrar_recusadas(work, c, lote)
    pedido_gancho = "; ".join(o["nota"].strip() for o in c.get("edicoes") or [] if o.get("tipo") == "foto_gancho" and (o.get("nota") or "").strip())
    if trava and c.get("edicoes"):   # edição direta da Central: o que é mecânico vai direto no plano, sem IA
        passo("Edição direta: " + ", ".join(sorted(trava.areas)))
        no_motion = [t["op"] for t in trocas_motion]
        feitas, edicoes_ia = aplicar_edicoes_diretas(W, cid, plan, work / "transcript.json", [o for o in c["edicoes"] if o not in no_motion], ep["id"])
        if trocas_motion:
            log("edição direta do", cid + ":", len(trocas_motion), "troca(s) de foto do motion")
        log("edição direta do", cid + ":", len(feitas), "aplicada(s) sem IA,", len(edicoes_ia), "com IA")
    if trava and c.get("edicoes") and not edicoes_ia:
        trava.aplicar()
    elif trava:
        passo("Ajuste: " + ", ".join(sorted(trava.areas)))
        extra = ""
        if "broll" in trava.areas:
            extra += "B-ROLL: " + broll + "\n"
        if "gancho" in trava.areas:
            extra += "FOTO DO GANCHO (hook.media): " + foto + "\n"
        if "fonte" in trava.areas:
            extra += ("FONTE e @: são desenhadas pelo motor do estilo (Montserrat e o @ do canal já vêm do estilo); se o pedido for só isso, "
                      "não há o que mudar no plan.json: responda ok e diga isso nas notas.\n")
        itens_txt = (texto_itens(itens_das_edicoes(edicoes_ia)) if edicoes_ia else texto_itens(trava.itens))
        claude(AJUSTE_TIMEU.format(cid=cid, W=W, ref=ref, itens=itens_txt, extra=extra + instrucoes, prints=texto_prints(prints)),
               W, "sonnet", ao_passo=passo, limite=2100 if higgs else 900, higgs=higgs, higgs_lote=lote["id"])
        desfeito = trava.aplicar()
        if desfeito:
            log("ajuste do", cid, "desfeito fora do pedido:", ", ".join(desfeito))
    else:
        passo("Plano do corte (gancho, legenda, B-roll)")
        pedido = DECISAO_TIMEU.format(cid=cid, W=W, ref=ref, foto=foto, broll=broll, instrucoes=instrucoes,
                                enfase=('NÃO use "enfase" (a tela branca com a frase): este formato não tem; deixe "enfase": [].'
                                        if formato_02(estilo) or formato_canal2(estilo) else "Ênfase (frase de impacto) conforme as regras do estilo, se fizer sentido."),
                                ajuste=("AJUSTE PEDIDO PELO EDITOR (o corte já existe): " + c["ajuste"] + ". Mude só isso; se for câmera/enquadramento, "
                                        "ajuste cx/cy/stack dos shots daquele trecho conferindo o episodio.json (câmeras) e quem fala "
                                        "(os planos já foram refeitos pelo mapa de câmeras). Se quem fala NÃO aparece em nenhuma câmera do bruto "
                                        "naquele momento, reenquadrar não resolve: cubra o trecho com B-roll ou com a foto do gancho, ou tire a fala "
                                        "se o corte continuar fazendo sentido, e diga isso nas notas.\n" + texto_prints(prints))
                                if c.get("ajuste") else "")
        decidir = lambda extra: claude(pedido + extra, W, "sonnet", ao_passo=passo, limite=2100 if higgs else 900, higgs=higgs, higgs_lote=lote["id"])
        if c.get("ajuste"):   # pedido do editor pode tirar fala de propósito (ex.: quem fala não aparece em câmera nenhuma)
            decidir("")
        else:
            com_fala_travada(decidir, work, cid, "a etapa editorial")
    def broll_ok():   # regra do time: b-roll é vídeo com movimento e nunca se repete (no corte nem entre cortes)
        if trava:
            trava.aplicar()
        if not trava or trava.livres is None or "broll" in trava.areas or "gancho" in trava.areas:
            garantir_broll(W, cid, plan, passo, higgs, lote["id"], pedido_gancho)   # no Canal 2 o plano não tem b-roll: confere a foto do gancho
        tirados = respeitar_editor(work)   # o que o editor tirou na Central não volta por etapa automática
        if tirados:
            log("decisão do editor no", cid + ": tirado de novo", ", ".join(tirados))
    broll_ok()
    quem_fala(W, cid, plan, passo, trava, estilo, higgs, lote["id"], centrar=novo_enq)   # pessoa errada na tela (falante fora da imagem)
    if pedidos_pessoa:   # o editor disse quem deve aparecer: vale acima da medida de voz
        mapa_ep = mapa_do_episodio(W.parent)
        nao_deu = (pessoa_pedida(W, cid, plan, pedidos_pessoa, mapa_ep, passo, trava, higgs, lote["id"], novo_enq) if mapa_ep
                   else "o episódio não tem o mapa de quem é quem; diga o lado (esquerda/direita)")
    broll_ok()
    faltam = ritmo_faltando(plan, work / "transcript.json") if not trava or trava.livres is None or "broll" in trava.areas else []
    # Glautin (qualquer motion) não completa a regra dos 12 s: encher a janela trazia b-roll sem relação com a fala (flores para
    # "30 mil restaurantes", lote 66); fica só o b-roll que a decisão do corte escolheu pelo que ele está dizendo
    if faltam and not (formato_canal2(estilo) or (formato_glautin(estilo) and not glautin_titeu(estilo))):   # regra dos 12 s: completa as janelas vazias (uma rodada) e confere as imagens de novo
        log("ritmo do", cid, "faltando em:", faltam)
        passo("Completando o ritmo (um momento visual a cada 12 s)")
        claude(RITMO.format(cid=cid, W=W, janelas=", ".join("{}–{} s".format(a, b) for a, b in faltam),
                            regras=REGRAS_BROLL.format(pexels=_pexels(), bib=BIBLIOTECA_CW, proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum")),
               W, "sonnet", ao_passo=passo, limite=1800, higgs=higgs, higgs_lote=lote["id"])
        broll_ok()
        resto = ritmo_faltando(plan, work / "transcript.json")
        if resto:
            log("ritmo do", cid, "ainda sem momento visual em:", resto)
    if not trava or trava.livres is None or "legenda" in trava.areas:   # revisão final do texto que vai para a tela
        ref_txt = work / "fala_episodio.txt"
        ref_txt.write_text(fala_do_episodio(ep["id"], work / "transcript.json"), encoding="utf-8")
        rodar("Revisão final da legenda", [AQUI / "legendas.py", "final", "work/{}/transcript.json".format(cid),
                                           "--contexto", "{} · corte \"{}\"".format(ep["nome"], c["titulo"]), "--referencia", ref_txt], ok=(0, 1), tempo=300)
    def sem_logo():   # Canal 2 não leva a marca do CW Cast: o render sai sem o logo (antes ele era borrado depois, e o borrão aparecia)
        if not (formato_canal2(estilo) or formato_glautin(estilo)):
            return
        try:
            pl = json.loads(plan.read_text(encoding="utf-8"))
            antes = json.dumps(pl, sort_keys=True)
            so = pl.setdefault("style_overrides", {})
            so["logo"] = dict(so.get("logo") or {}, file="")
            if formato_glautin(estilo):   # perfil pessoal: sem card de CTA, sem tela de ênfase, sem clique na legenda
                pl.pop("cta", None)
                pl["enfase"] = []
                so["captions"] = dict(so.get("captions") or {}, highlight_sfx={})
                if glautin_editorial(estilo) or glautin_cinema(estilo):   # textos desenhados por cima: gancho sem flash nem estrondo
                    so["hook_fx"] = dict(so.get("hook_fx") or {}, bed="", riser="", flash="", boom={"file": ""}, whoosh={"file": ""})
                elif not glautin_titeu(estilo):   # "MOTION: TIMEU": legenda e headline brancas, sem o amarelo do Titeu
                    so["captions"]["highlight"] = "#FFFFFF"
                    so["headline"] = dict(so.get("headline") or {}, highlight="#FFFFFF")
            if json.dumps(pl, sort_keys=True) != antes:
                plan.write_text(json.dumps(pl, ensure_ascii=False, indent=1), encoding="utf-8")
        except (OSError, ValueError) as e:
            log("logo do", cid, "não saiu:", e)
    for ciclo in range(3):
        sem_logo()
        rodar("Enquadramento", ["scripts/movimento.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
        rodar("Revisão técnica", ["tools/plan_validate.py", "work/{}/plan.json".format(cid), "--root", ".", "--saida-prefixo", "saida/"], ok=(0, 1))
        respeitar_editor(work)
        if limpar_shots(work):
            log("planos de câmera do", cid, "colados ou no fim do vídeo: tirados antes do render")
        if not formato_dark(estilo) and not formato_nanquim(estilo):
            passo("Emendas no silêncio")
            em_ = emendas_no_silencio(W, cid, plan)
            if em_:
                log("emendas do", cid, "levadas ao silêncio:", ", ".join(em_))
        rodar("Render da prévia", ["scripts/render.py", "work/{}/plan.json".format(cid), "--preview"], tempo=1800)
        rodar("Revisão técnica", ["tools/gates.py", "work/{}/plan.json".format(cid), "--root", ".", "--video", "saida/{}_rascunho.mp4".format(cid),
                                  "--json", "work/{}/gates.json".format(cid), "--replay"], ok=(0, 1, 2))
        try:
            g = json.loads((work / "gates.json").read_text())
        except (OSError, ValueError):
            g = {}
        falhas = [x for x in g.get("gates") or [] if x.get("status") == "FAIL"]
        reprov_broll = (analisar_broll(W, cid, rodar) if not trava or trava.livres is None or "broll" in trava.areas else "")   # antes não rodava
        enq = enquadrar_por_rosto(W, cid, plan, passo, trava, aplicar=ciclo == 0)   # pessoa colada na borda: corrige o cx do plano
        trilha = trilha_no_limite(W, cid, plan, trava)   # música alta sob a voz: baixa e refaz a prévia
        if (g.get("geral") != "FAIL" or not falhas) and not reprov_broll and not enq.get("refazer") and not trilha or ciclo == 2:
            break
        passo("Corrigindo o que os gates reprovaram")
        extra = ""
        if reprov_broll:
            extra += "\nO ANALISADOR DE B-ROLL REPROVOU (corrija em plan.json, trocando ou movendo o b-roll):\n" + reprov_broll
        if (g.get("geral") == "FAIL" and falhas) or extra:
            corrigir = lambda aviso: claude(CORRIGE_TIMEU.format(cid=cid, W=W, ref=ref) + extra + aviso, W, "sonnet", ao_passo=passo, limite=900)
            if trava and "corte" in trava.areas:   # o editor pediu mexer nos trechos: a correção pode mexer também
                corrigir("")
            else:
                com_fala_travada(corrigir, work, cid, "a correção dos gates")
        broll_ok()
    graves = [x.get("msg") or "" for x in falhas if QC_GRAVE.search(x.get("msg") or "")]
    if any(QC_LEGENDA.search(m) for m in graves) and (not trava or trava.livres is None or "legenda" in trava.areas):
        passo("Legenda fora do tempo da fala: encaixando na voz medida")   # a correção da IA não resolveu: tentativa mecânica
        rodar("Pontas e emendas", ["scripts/refinar_inicios.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
        rodar("Pontas e emendas", ["scripts/encaixar_voz.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
        if trava:   # ajuste só de legenda: o encaixe não mexe nas pontas nem nos trechos do corte
            desfeito = trava.aplicar()
            if desfeito:
                log("encaixe da legenda do", cid, "desfeito fora do pedido:", ", ".join(desfeito))
        sem_logo()
        rodar("Render da prévia", ["scripts/render.py", "work/{}/plan.json".format(cid), "--preview"], tempo=1800)
        rodar("Revisão técnica", ["tools/gates.py", "work/{}/plan.json".format(cid), "--root", ".", "--video", "saida/{}_rascunho.mp4".format(cid),
                                  "--json", "work/{}/gates.json".format(cid), "--replay"], ok=(0, 1, 2))
        try:
            g = json.loads((work / "gates.json").read_text())
        except (OSError, ValueError):
            g = {}
        graves = [x.get("msg") or "" for x in g.get("gates") or [] if x.get("status") == "FAIL" and QC_GRAVE.search(x.get("msg") or "")]
    if graves:   # sobrou defeito grave: a prévia chega marcada e não vai sozinha para a Publicação
        log("corte", cid, "vai para a prévia com defeito na conferência:", "; ".join(graves)[:400])
        (work / "qc_grave.json").write_text(json.dumps(graves, ensure_ascii=False), encoding="utf-8")
    sem_logo()
    respeitar_editor(work)
    limpar_shots(work)
    if not formato_dark(estilo) and not formato_nanquim(estilo):
        em_ = emendas_no_silencio(W, cid, plan)   # a correção dos gates pode ter mexido nos trechos depois da prévia
        if em_:
            log("emendas do", cid, "levadas ao silêncio antes do final:", ", ".join(em_))
    rodar("Render final", ["scripts/render.py", "work/{}/plan.json".format(cid)], tempo=2400)
    rodar("Revisão técnica", ["tools/final_probe.py", "saida/{}.mov".format(cid), "--perfil", "final"], ok=(0, 1))
    final, previa = W / "saida" / "{}.mov".format(cid), W / "saida" / "{}_preview.mp4".format(cid)
    try:
        hook_dur = float((json.loads(plan.read_text(encoding="utf-8")).get("hook") or {}).get("duration") or 0)
    except (OSError, ValueError):
        hook_dur = 0.0
    def motion():
        if formato_02(estilo):   # Padrão #02: fotos reais, transições com desfoque e SFX (formato ROI Hunters, 24/10/2026)
            motion_fluido(cid, W, work, final, previa, pasta, passo, lote, hook_dur, reusar=bool(trava and trava.reaproveitar_motion()), trocar=trocas_motion)
        elif glautin_editorial(estilo):   # Glautin no modelo Editorial: desenhado por cima do corte sem legenda
            motion_glautin(cid, W, work, final, previa, pasta, passo, c, ep, reusar=bool(trava and trava.reaproveitar_motion()))
        elif glautin_cinema(estilo):   # Glautin (padrão desde 17/11): cinema escuro desenhado por cima do corte sem legenda
            motion_glautin(cid, W, work, final, previa, pasta, passo, c, ep, reusar=bool(trava and trava.reaproveitar_motion()), modelo="cinema")
        elif formato_glautin(estilo) and not glautin_titeu(estilo):   # Glautin com "MOTION: TIMEU": o corte do Titeu + motion da marca (timeu01)
            motion_timeu(cid, W, work, final, previa, pasta, passo, so_telas=True)
        elif formato_canal2(estilo):   # segundo canal: edição básica com frases animadas e imagens da internet/Higgsfield
            motion_fluido(cid, W, work, final, previa, pasta, passo, lote, hook_dur, tema="canal2", arroba=arroba_do_estilo(estilo),
                          reusar=bool(trava and trava.reaproveitar_motion()), trocar=trocas_motion)

    def limpar_final():   # flash branco de 1–3 quadros nas transições: o time lia como "bug de frame na transição" (cortes 69 e 78)
        import qc_video
        try:
            n = qc_video.tirar_flash(final)
        except Exception as e:
            log("flash do", cid, "não saiu:", e)
            return
        try:   # a fala não pode estar acontecendo no último instante (o fim_da_frase já cuida no plano; aqui fica medido no log)
            f = qc_video.fim(final)
            if f.get("voz_ate_o_fim"):
                log("ATENÇÃO corte", cid, "termina com voz no último instante:", f)
        except Exception:
            pass
        if n:
            log("corte", cid, "sem flash em", n, "transição(ões)")
            if previa.exists():
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                                "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
    if trava and c.get("edicoes"):   # (1.84.1) troca de b-roll que não achou vídeo novo (banco já usado, Higgsfield recusou): a imagem pedida entra pelo motion
        try:
            vis_ = [(float(b.get("start") or 0), float(b.get("start") or 0) + float(b.get("dur") or 0)) for b in json.loads(plan.read_text(encoding="utf-8")).get("broll") or []]
            ja = {round(t["t"], 1) for t in trocas_motion}
            for o in c["edicoes"]:
                if (o.get("tipo") in ("momento_trocar", "momento_adicionar") and o.get("t") is not None and round(float(o["t"]), 1) not in ja
                        and not any(a_ - 0.6 <= float(o["t"]) + 0.3 <= b_ + 0.6 for a_, b_ in vis_)):
                    trocas_motion.append({"t": float(o["t"]), "nota": (o.get("nota") or "").strip(), "op": o})
                    log("edição direta do", cid + ": b-roll de", _mm(float(o["t"])), "ficou vazio, a imagem entra pelo motion")
        except (OSError, ValueError) as e:
            log("reserva do motion no", cid, ":", e)
    motion()
    limpar_final()
    def meios_broll():   # a conferência olha o meio de cada b-roll e cada momento citado no pedido (0:12, 0:18–0:29)
        ts = []
        for i in (trava.itens if trava else itens_ajuste(c.get("ajuste") or "")):
            if i["t0"] is not None:
                ts += [i["t0"] + 0.3] + ([(i["t0"] + i["t1"]) / 2, i["t1"] - 0.3] if i["t1"] - i["t0"] > 1 else [])
        try:
            ts += [float(b["start"]) + float(b.get("dur") or 0) / 2 for b in json.loads(plan.read_text(encoding="utf-8")).get("broll") or []][:6]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return ts[:12]
    falhou_leg = [o for o in (c.get("edicoes") or []) if o.get("tipo") == "palavra" and final.exists()
                  and (not legenda_tem(work, o.get("para")) or (_sem_pont(o.get("de")) not in _sem_pont(o.get("para")) and legenda_tem(work, o.get("de"))))]
    mec_ok, mec_falhas = conferir_edicoes(work, [o for o in c.get("edicoes") or [] if o.get("tipo") != "palavra"
                                                 and (o not in (edicoes_ia or []) or o.get("tipo") in ("momento_remover", "momento_trocar", "momento_adicionar", "foto_gancho"))],
                                          trava.antes["plan.json"] if trava else None,
                                          ((trava.antes.get("cenas_fluido.json") or {}).get("cenas") if trava else None)) if c.get("edicoes") else ([], [])
    if mec_falhas:
        log("edição direta do", cid, "não ficou no vídeo:", "; ".join(mec_falhas))
    fechar_conferencia = None
    if c.get("edicoes") and not edicoes_ia and not falhou_leg and final.exists():   # só edição mecânica: conferida no plano que virou vídeo
        feitas_txt = mec_ok + [texto_edicao(o) for o in c["edicoes"] if o.get("tipo") == "palavra"]
        registrar_conferencia(c, {"atendido": not mec_falhas, "destino": "pontual",
                                  "motivo": ("NÃO FICOU no vídeo: " + "; ".join(mec_falhas) + ". " if mec_falhas else "")
                                  + ("Conferido no vídeo que saiu: " + "; ".join(feitas_txt) if feitas_txt else "")}, cid, work)
    elif c.get("ajuste") and final.exists():   # ajuste garantido: confere, e se não atendeu corrige uma vez e confere de novo
        if edicoes_ia or falhou_leg:   # a conferência julga o que foi para a IA e a troca de legenda que não apareceu no vídeo
            c = dict(c, ajuste="\n".join(texto_edicao(o) for o in (edicoes_ia or []) + [o for o in falhou_leg if o not in (edicoes_ia or [])]))
        r = conferir_ajuste(c, final, pasta, prints, passo, work / "transcript.json", meios_broll())
        if not r.get("atendido") and not r.get("ouvir"):   # só falta ouvir: refazer gastava render e podia estragar a trilha certa
            passo("O ajuste não ficou bom: corrigindo de novo")
            claude(CORRIGE_TIMEU.format(cid=cid, W=W, ref=ref) + "\nO PEDIDO DO EDITOR AINDA NÃO FOI ATENDIDO (mexa só nestes itens): "
                   + (texto_itens(trava.itens) if trava else c["ajuste"])
                   + "\nO que a conferência viu: " + (r.get("motivo") or "") + (r.get("_medicoes") or "") + "\n" + texto_prints(prints)
                   + ("\n" + REGRAS_BROLL.format(pexels=_pexels(), bib=BIBLIOTECA_CW, proibidos=", ".join(nomes_broll_proibidos(W, cid)) or "nenhum") if higgs else ""),
                   W, "sonnet", ao_passo=passo, limite=2100 if higgs else 900, higgs=higgs, higgs_lote=lote["id"])
            broll_ok()
            rodar("Enquadramento", ["scripts/movimento.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
            sem_logo()
            rodar("Render final", ["scripts/render.py", "work/{}/plan.json".format(cid), "--preview"], tempo=1800)
            regravar_graves()
            rodar("Render final", ["scripts/render.py", "work/{}/plan.json".format(cid)], tempo=2400)
            motion()   # o render novo sai sem o motion do formato: aplica de novo antes de conferir
            limpar_final()
            r = conferir_ajuste(c, final, pasta, prints, passo, work / "transcript.json", meios_broll())

        def fechar_conferencia(r):
            resta, usados = higgs_restante(lote)
            if mec_falhas:   # edição mecânica que não ficou: a conferência não pode dizer "atendido"
                r["atendido"] = r["ouvir"] = False
                r["motivo"] = "NÃO FICOU no vídeo: " + "; ".join(mec_falhas) + ". " + (r.get("motivo") or "")
            if not r.get("atendido") and not r.get("ouvir") and higgs and resta <= 0:   # o time vê a causa real na Central
                r["motivo"] = "Orçamento de Higgsfield do lote acabou ({}/{}), então não deu para gerar b-roll novo. {}".format(usados, higgs, r.get("motivo") or "")
            if nao_deu:
                r["ouvir"] = False
                r["motivo"] = "Do pedido de quem aparece, não deu: {}. {}".format(nao_deu, r.get("motivo") or "")
            registrar_conferencia(c, r, cid, work)
        fechar_conferencia(r)
    if trava:   # o time vê na Central o que a esteira entendeu do pedido e o que mudou de verdade
        srv("corte", id=c["id"], ajuste_mudancas=("entendi: {} · mudou: {}{}".format(entendido, trava.resumo(), " · não deu: " + nao_deu if nao_deu else ""))[:900])
    try:   # a ficha do corte (o time vê e edita ao lado da prévia)
        ficha = montar_ficha(W, cid, plan, work / "transcript.json")
        if ficha:
            srv("corte", id=c["id"], ficha=ficha)
    except Exception as e:
        log("ficha do", cid, "não foi:", e)
    if not final.exists():
        raise Falhou("o render final não gerou saida/{}.mov".format(cid))
    mapa = mapa_do_episodio(W.parent)
    if mapa:   # trava de entrega: a pessoa errada na tela é MEDIDA no vídeo que saiu (Felipe, 09/11/2026)
        passo("Conferindo quem aparece × quem fala no vídeo final")
        frases_final = work / "transcript.json" if mesma_linha_do_tempo(final, work) else None
        pe = _sem_os_pedidos(pessoa_errada(final, mapa, frases_final), work)
        pode_enq = not trava or trava.livres is None or "enquadramento" in trava.areas
        if pe and pe[1] and pode_enq and mesma_linha_do_tempo(final, work):
            passo("Pessoa errada na tela: corrigindo o enquadramento")
            if corrigir_pessoa_errada(W, cid, plan, pe[1], mapa, passo, higgs, lote["id"], estilo, novo_enq):
                broll_ok()
                rodar("Enquadramento", ["scripts/movimento.py", "work/{}/plan.json".format(cid)], ok=(0, 1))
                sem_logo()
                respeitar_editor(work)
                limpar_shots(work)
                rodar("Render da prévia", ["scripts/render.py", "work/{}/plan.json".format(cid), "--preview"], tempo=1800)
                regravar_graves()
                rodar("Render final", ["scripts/render.py", "work/{}/plan.json".format(cid)], tempo=2400)
                motion()
                limpar_final()
                passo("Conferindo quem aparece × quem fala de novo")
                pe = _sem_os_pedidos(pessoa_errada(final, mapa, frases_final), work) or pe
                if fechar_conferencia:   # a conferência do pedido julgou o vídeo de antes desta correção (l50c04: "não
                    passo("Conferindo o pedido de ajuste no vídeo corrigido")   # atendido" de um trecho já corrigido)
                    fechar_conferencia(conferir_ajuste(c, final, pasta, prints, passo, work / "transcript.json", meios_broll()))
        if pe:
            frac, trechos = pe
            log("corte", cid, ": pessoa errada na tela em {:.0%} do corte".format(frac), trechos or "")
            if frac > ERRADA_TRAVA and not c.get("ajuste"):
                raise SemFalante("Não entregue: a pessoa errada aparece na tela em {:.0%} do corte ({}). O episódio mostra quem ouve "
                                 "enquanto o outro fala nesse trecho.".format(frac, ", ".join("{:.0f}–{:.0f} s".format(a, b) for a, b in trechos[:6])))
            if trechos:
                arq = work / "enquadramento.json"
                try:
                    e = json.loads(arq.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    e = {}
                e["errada"] = trechos
                arq.write_text(json.dumps(e, ensure_ascii=False), encoding="utf-8")
    registrar_broll(W, cid, plan)
    return final, (previa if previa.exists() else final)


PLANO_DARK = """Você é o Breu, o editor do canal dark de cortes (%%ARROBA%%), no estilo Dark-01 · Noir Motion. Ninguém está olhando:
decida e responda. Corte %%CID%% do episódio "%%EPISODIO%%", %%DUR%% s. Título da seleção: %%TITULO%%. Gancho da seleção: %%GANCHO%%
%%AJUSTE%%
FALA DO CORTE (segundo do corte: frase). Todos os tempos abaixo e na resposta são segundos DO CORTE:
%%FALAS%%

Escreva o ROTEIRO DE MOTION. O motor desenha tudo; você decide o quê e quando.
- titulo: até 7 palavras, afirmação forte, com 1 ou 2 palavras-chave entre *asteriscos* (viram a barra vermelha). Ex.: "Fidelidade só funciona no *3º pedido*".
- gancho: {"de": s, "ate": s}: a frase mais forte do corte, de 4 a 6 s, do começo de uma frase até ela acabar (nunca no meio da fala).
  Ela abre o vídeo, depois o corte começa do início.
- cenas: uma peça de motion a cada 6 a 10 s, sem sobrepor, cada uma de 3 a 9 s, começando quando o assunto é falado (4 a 7 num corte de 60 s).
  Varie os tipos. Tipos:
  - tipografia: {"tipo": "tipografia", "de": s, "ate": s, "linhas": ["Não viu", "~resultado", "*Parou*"], "tempos": [s, s, s]}
    2 ou 3 linhas de 1 a 2 palavras ditas na fala; "~" = linha cinza, "*...*" = linha grande com sublinhado vermelho (só uma);
    tempos = quando cada linha é falada, contados do "de" da cena.
  - contador: {"tipo": "contador", "de": s, "ate": s, "valor": 64, "sufixo": "%", "prefixo": "No 3º pedido", "sub": "dos clientes fidelizam",
    "grafico": {"valores": [34, 64], "rotulos": ["1º pedido", "3º pedido"], "destaque": 1, "legenda": "clientes que voltam"}}
    só com número FALADO; a cena começa ~1,2 s antes de o número ser dito. "grafico" só se a fala tiver 2+ números comparáveis.
  - icones: {"tipo": "icones", "de": s, "ate": s, "itens": [["celular", "Rede social", s], ["carrinho", "Cardápio digital", s]]}
    2 ou 3 itens (rótulo de 1 a 2 palavras); o terceiro número = quando é falado, do "de" da cena. Ícones: %%ICONES%%.
  - linha_tempo: {"tipo": "linha_tempo", "de": s, "ate": s, "marcos": [{"topo": "2019", "texto": "abriu", "em": s}, {"topo": "2021", "texto": "quase quebrou", "em": s, "destaque": true}, ...]}
    3 marcos, só quando a fala conta uma sequência (anos, etapas, 1º/3º/10º).
  - comparacao: {"tipo": "comparacao", "de": s, "ate": s, "esq": "Plataforma", "dir": "Canal próprio", "linhas": [["Taxa de 16%", "Taxa de *6%*"], ...]}
    2 ou 3 linhas de até 4 palavras, quando a fala compara duas coisas.
- zooms: 1 a 3 segundos de frases de impacto, fora das cenas.
- destaques: 6 a 12 palavras da fala que ficam vermelhas na legenda (termos-chave, sem artigo).
- convidado: "Nome · papel" de quem fala, só se você tiver certeza pelo título do episódio ou pela fala; senão "".
- pergunta: pergunta curta que puxa comentário no fim.
- legenda_post: legenda para o Instagram (2 a 3 linhas + 3 hashtags), sem citar Cardápio Web nem CW Cast.
Todo texto em português correto, com acento. Nada inventado: número, fato e nome só se forem ditos.
Responda APENAS com JSON: {"titulo": "...", "gancho": {...}, "cenas": [...], "zooms": [...], "destaques": [...], "convidado": "", "pergunta": "...", "legenda_post": "..."}"""

TRILHAS_DARK = ["broken-glass-dyalla.mp3", "not-my-first-rodeo-dyalla.mp3"]


def _falas_dark(words):
    """A fala do corte em frases curtas com o segundo do começo ("12.3: o terceiro pedido fideliza..."), para o roteiro."""
    out, cur, t0 = [], [], None
    for k, w in enumerate(words):
        if t0 is None:
            t0 = float(w["start"])
        cur.append(w["w"])
        prox = words[k + 1] if k + 1 < len(words) else None
        if prox is None or re.search(r"[.!?]$", w["w"]) or len(cur) >= 14 or float(prox["start"]) - float(w["end"]) > 0.6:
            out.append("{:.1f}: {}".format(t0, " ".join(cur)))
            cur, t0 = [], None
    return "\n".join(out)


def produzir_dark(c, ep, W, cid, bruto, ini, fim, pasta, passo, rodar, estilo):
    """Breu (canal dark): a esteira prepara o trecho como no Titeu (pontas no vale do som, transcrição sem silêncios, revisão da
    legenda), o Claude escreve o roteiro de motion e o motor Dark-01 (scripts/dark01.py) desenha o vertical quadro a quadro."""
    work = W / "work" / cid
    tr = work / "transcript.json"
    roteiro = work / "dark_plano.json"
    if not (c.get("ajuste") and tr.exists()):
        if work.exists():   # tentativa anterior: guarda e começa limpo
            shutil.move(str(work), str(W / "work" / "{}_antigo_{}".format(cid, int(time.time()))))
        work.mkdir(parents=True)
        ranges = "{}-{}".format(mmss_t(ini), mmss_t(fim))
        saida = rodar("Pontas no vale do som", ["tools/pontas.py", "--src", bruto, "--ranges", ranges], ok=(0, 1))
        linha = next((l for l in saida.splitlines() if l.startswith("RANGES:")), "")
        sug = linha.split(":", 1)[1].strip() if linha else ""
        medido = bool(sug) and not re.search(r"^FAIL", saida, re.M)
        rodar("Transcrição do trecho", ["scripts/transcribe.py", "--src", bruto, "--ranges", sug if medido else ranges, "--out", "work/" + cid,
                                        "--cut-silence", "0.8", "--cut-gaps", "0", "--keep-pause", "0.24", "--prompt", PROMPT_WHISPER]
                                       + (["--no-snap-edges"] if medido else []), tempo=1200)
        rodar("Revisão das legendas", [AQUI / "legendas.py", "revisar", "work/{}/transcript.json".format(cid),
                                       "--contexto", "{} · corte \"{}\"".format(ep["nome"], c["titulo"])], ok=(0, 1), tempo=300)
    t = json.loads(tr.read_text(encoding="utf-8"))
    rg = [(float(a), float(b)) for a, b in t.get("ranges") or []]
    words = [w for w in t.get("words") or [] if (w.get("w") or "").strip()]
    if not rg or not words:
        raise Falhou("transcrição do corte sem trechos ou sem palavras")
    dur = round(sum(b - a for a, b in rg), 3)
    base = work / "base_dark.mp4"
    if not base.exists() or base.stat().st_mtime < tr.stat().st_mtime:   # o vídeo horizontal do corte: trechos do bruto juntos, em 1080p
        passo("Vídeo horizontal do corte")
        ins, fc = [], []
        for k, (a, b) in enumerate(rg):
            ins += ["-ss", "{:.3f}".format(a), "-t", "{:.3f}".format(b - a), "-i", str(bruto)]
            fc.append("[{k}:v]fps=30,scale=1920:1080:flags=lanczos,setsar=1,setpts=PTS-STARTPTS[v{k}];[{k}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                      "asetpts=PTS-STARTPTS,afade=t=in:d=0.02,afade=t=out:st={o:.3f}:d=0.02[a{k}]".format(k=k, o=max(0, b - a - 0.02)))
        fc.append("".join("[v{k}][a{k}]".format(k=k) for k in range(len(rg))) + "concat=n={}:v=1:a=1[v][a]".format(len(rg)))
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y"] + ins + ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-f", "mov", str(base)],
                           capture_output=True, text=True, timeout=2400)
        if r.returncode or not base.exists():
            raise Falhou("vídeo horizontal do corte: " + (r.stderr or "")[-300:])
    (work / "dark_palavras.json").write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    ajuste = ""
    if c.get("ajuste") and roteiro.exists():
        ajuste = ("\nAJUSTE PEDIDO PELO EDITOR (o corte já foi feito; mude SÓ isto e mantenha o resto do roteiro anterior):\n"
                  + texto_itens(itens_ajuste(c["ajuste"])) + "\nROTEIRO ANTERIOR:\n" + roteiro.read_text(encoding="utf-8")[:6000] + "\n")
    import dark01
    prompt = (PLANO_DARK.replace("%%ARROBA%%", arroba_do_estilo(estilo) or "o canal").replace("%%CID%%", cid).replace("%%EPISODIO%%", ep["nome"])
              .replace("%%DUR%%", "{:.1f}".format(dur)).replace("%%TITULO%%", c["titulo"]).replace("%%GANCHO%%", c.get("gancho") or "(nenhum)")
              .replace("%%AJUSTE%%", ajuste).replace("%%FALAS%%", _falas_dark(words)).replace("%%ICONES%%", ", ".join(sorted(dark01.ICONES))))
    passo("Roteiro de motion (Breu)")
    r = json_final(claude(prompt, work, "sonnet", ao_passo=passo, limite=600))
    if not r.get("titulo") or not isinstance(r.get("cenas"), list):
        raise Falhou("o roteiro de motion veio sem título ou sem cenas")
    plano = {"video": str(base), "palavras": str(work / "dark_palavras.json"), "saida": str(W / "saida" / "{}.mp4".format(cid)), "duracao": dur,
             "titulo": r["titulo"], "arroba": arroba_do_estilo(estilo) or "", "gancho": r.get("gancho"), "cenas": r["cenas"],
             "zooms": r.get("zooms") or [], "destaques": r.get("destaques") or [], "convidado": (r.get("convidado") or "").strip(), "nome_em": 4.0,
             "fim": {"texto": "", "sub": "", "pergunta": r.get("pergunta") or ""},   # sem "parte 2 / no perfil" (04/11)
             "trilha": TRILHAS_DARK[int(c.get("ordem") or 0) % len(TRILHAS_DARK)]}
    plano = dark01.limpar_plano(plano, dur)
    roteiro.write_text(json.dumps(plano, ensure_ascii=False, indent=1), encoding="utf-8")
    (W / "saida").mkdir(exist_ok=True)
    rodar("Render do Breu (Dark-01)", [AQUI / "dark01.py", roteiro], tempo=3600)
    final = W / "saida" / "{}.mp4".format(cid)
    previa = W / "saida" / "{}_preview.mp4".format(cid)
    if not final.exists():
        raise Falhou("o motor Dark-01 não gerou saida/{}.mp4".format(cid))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                    "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
    if r.get("legenda_post"):
        (pasta / "legenda_post_ia.txt").write_text(r["legenda_post"].strip(), encoding="utf-8")
    base.unlink(missing_ok=True)   # ~1 GB por corte; o disco do servidor anda cheio
    log("Breu:", cid, "com", len(plano["cenas"]), "cena(s) de motion:", ", ".join(x["tipo"] for x in plano["cenas"]))
    return final, (previa if previa.exists() else final)


PLANO_NANQUIM = """Você é o Nanquim, o editor de cortes reflexivos em P&B (para donos de restaurante pararem e se reconhecerem).
Ninguém está olhando: decida e responda. Corte %%CID%% do episódio "%%EPISODIO%%", %%DUR%% s. Título da seleção: %%TITULO%%.
Motivo da seleção: %%MOTIVO%%
TIPO DO CORTE: %%TIPO%%
%%AJUSTE%%
A legenda do corte já está dividida em FRASES (número | segundo do corte | texto, em CAIXA ALTA). Cada frase vira um bloco de
legenda montado palavra por palavra, branco, na metade de baixo da imagem:
%%FRASES%%

Decida, frase a frase:
- "grande": a PALAVRA-CHAVE da frase, que entra em tamanho grande (o substantivo ou verbo que carrega o sentido ou a emoção:
  SUPERPODER, ALEGRIA, CONQUISTA, NINGUÉM, A OBRIGAÇÃO, RADAR SOCIAL). Copie EXATAMENTE como está na frase (1 a 2 palavras
  seguidas). No máximo uma por frase; frase de ligação ("NÉ?", "POIS É", "E AÍ") fica sem. Em torno de 2 de cada 3 frases têm uma.
- "medio": true só para frase curta de peso sem uma palavra única de destaque ("VIVER O MOMENTO", "PRECISA SER VISTA"); 0 a 3 no corte.
- "impacto": true nas frases do ÁPICE EMOCIONAL do corte: a frase inteira fica em DESTAQUE (roxo). São as DECISÕES, CONFISSÕES e VIRADAS
  da história, ditas em primeira pessoa e com sentimento: "NÃO QUERO MAIS EMPRESA", "MAS EU VOU INVESTIR NAQUILO QUE / EU SEMPRE
  QUIS", "EU PERDI TUDO", "FOI AÍ QUE EU ENTENDI". Destaque é RARO: UM momento por corte (o ápice), no máximo 2 frases no total
  (só quando a mesma ideia ocupa duas frases seguidas). Na dúvida, não marque. NUNCA marque fato, número, lugar, tempo ou descrição ("CINCO ANOS", "UM HAMBÚRGUER POR SEMANA", "CHAPINHA DE 60 CM"),
  nem frase de ligação: número e fato podem ser "grande", mas não ficam em destaque.
- "virada": o segundo do corte em que acontece o ponto sentimental (a trilha cresce ali).
- "clima": "queda" (dificuldade, perda, medo), "virada" (ascensão, conquista, recomeço) ou "conselho" (pensamento para outros donos).
- No corte INSPIRADOR, só 2 palavras grandes no corte todo saem em DESTAQUE (roxo): marque "roxo": true nelas, nas palavras da
  ambição, da conquista ou do adversário (NÚMERO UM, DE FRENTE, PESSOAS CERTAS, SUPERPODER); as outras palavras grandes ficam brancas.
- "legenda_post": legenda para o Instagram, 2 a 3 linhas no tom do corte + 3 hashtags, sem citar Cardápio Web nem CW Cast.
Nada inventado: palavra-chave só se estiver na frase.
Responda APENAS com JSON: {"blocos": [{"n": 0, "grande": "AMIGO"}, {"n": 2, "grande": "SUPERPODER", "impacto": true}, {"n": 4, "medio": true}, ...], "virada": 36.5, "clima": "queda",
"legenda_post": "..."}"""


def _trilha_nanquim(W, cid, clima, ordem):
    """Trilha do catálogo do Nanquim no clima do corte, sem repetir a dos outros cortes do episódio neste estilo (se der)."""
    import nanquim
    cat = nanquim.catalogo()
    if not cat:
        return None
    usadas = set()
    for outro in (W / "work").glob("*/nanquim_plano.json"):
        if outro.parent.name.split("_")[0] == cid:
            continue
        try:
            usadas.add(((json.loads(outro.read_text(encoding="utf-8")).get("trilha") or {}).get("id")))
        except (OSError, ValueError):
            pass
    doclima = [t for t in cat if t.get("clima") == clima] or cat
    livres = [t for t in doclima if t["id"] not in usadas] or [t for t in cat if t["id"] not in usadas] or doclima
    return dict(livres[int(ordem or 0) % len(livres)])


def produzir_nanquim(c, ep, W, cid, bruto, ini, fim, pasta, passo, rodar, estilo):
    """Nanquim (cortes reflexivos P&B): a esteira prepara o trecho (pontas no vale do som, transcrição com pausas de 0,30–0,45 s
    entre frases, revisão da legenda), confere se quem fala aparece, o Claude escolhe a palavra-chave de cada frase, a virada e o
    clima da trilha, e o motor (scripts/nanquim.py) desenha o vertical quadro a quadro."""
    import nanquim
    import fcntl
    trava = open(W / "work" / ".{}.trava".format(cid), "w") if (W / "work").is_dir() else None
    if trava:   # uma produção por corte: duas ao mesmo tempo gravavam por cima do mesmo arquivo (cortes sem som/abertura, 05/11)
        try:
            fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Falhou("outra produção deste corte já está rodando")
    work = W / "work" / cid
    tr = work / "transcript.json"
    roteiro = work / "nanquim_plano.json"
    if not (c.get("ajuste") and tr.exists()):
        if work.exists():   # tentativa anterior: guarda e começa limpo
            shutil.move(str(work), str(W / "work" / "{}_antigo_{}".format(cid, int(time.time()))))
        work.mkdir(parents=True)
        ranges = "{}-{}".format(mmss_t(ini), mmss_t(fim))
        saida = rodar("Pontas no vale do som", ["tools/pontas.py", "--src", bruto, "--ranges", ranges], ok=(0, 1))
        linha = next((l for l in saida.splitlines() if l.startswith("RANGES:")), "")
        sug = linha.split(":", 1)[1].strip() if linha else ""
        medido = bool(sug) and not re.search(r"^FAIL", saida, re.M)
        # molde: entre frases 0,30–0,45 s (pausa maior que 0,45 s sai e fica 0,35 s); hesitação dentro da frase sai
        rodar("Transcrição do trecho", ["scripts/transcribe.py", "--src", bruto, "--ranges", sug if medido else ranges, "--out", "work/" + cid,
                                        "--cut-silence", "0.45", "--cut-gaps", "0", "--keep-pause", "0.35", "--prompt", PROMPT_WHISPER]
                                       + (["--no-snap-edges"] if medido else []), tempo=1200)
        rodar("Revisão das legendas", [AQUI / "legendas.py", "revisar", "work/{}/transcript.json".format(cid),
                                       "--contexto", "{} · corte \"{}\"".format(ep["nome"], c["titulo"])], ok=(0, 1), tempo=300)
    t = json.loads(tr.read_text(encoding="utf-8"))
    rg = [(float(a), float(b)) for a, b in t.get("ranges") or []]
    words = [w for w in t.get("words") or [] if (w.get("w") or "").strip()]
    if not rg or not words:
        raise Falhou("transcrição do corte sem trechos ou sem palavras")
    dur = round(sum(b - a for a, b in rg), 3)
    base = work / "base_nanquim.mov"
    if not base.exists() or base.stat().st_mtime < tr.stat().st_mtime:   # trechos do bruto juntos em 1080p; o último com +0,6 s de imagem
        passo("Vídeo horizontal do corte")
        ins, fc = [], []
        for k, (a, b) in enumerate(rg):
            ult = k == len(rg) - 1
            ins += ["-ss", "{:.3f}".format(a), "-t", "{:.3f}".format(b - a + (0.6 if ult else 0)), "-i", str(bruto)]
            fc.append("[{k}:v]fps=30,scale=1920:1080:flags=lanczos,setsar=1,setpts=PTS-STARTPTS[v{k}];[{k}:a]aformat=sample_rates=48000:"
                      "channel_layouts=stereo,atrim=0:{d:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.02,afade=t=out:st={o:.3f}:d=0.02{pad}[a{k}]".format(
                          k=k, d=b - a, o=max(0, b - a - 0.02), pad=",apad=whole_dur={:.3f}".format(b - a + 0.6) if ult else ""))
        fc.append("".join("[v{k}][a{k}]".format(k=k) for k in range(len(rg))) + "concat=n={}:v=1:a=1[v][a]".format(len(rg)))
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y"] + ins + ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-f", "mov", str(base)],
                           capture_output=True, text=True, timeout=2400)
        if r.returncode or not base.exists():
            raise Falhou("vídeo horizontal do corte: " + (r.stderr or "")[-300:])
    # quem fala aparece? (o recorte segue o rosto de quem fala; se a imagem mostra só quem ouve, não vale produzir)
    passo("Quem fala aparece na imagem?")
    fal = work / "falante.json"
    if not fal.exists() or fal.stat().st_mtime < base.stat().st_mtime or '"v": 2' not in fal.read_text(encoding="utf-8")[:20]:
        r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base), "--ate", "{:.2f}".format(dur), "--json", str(fal)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode:
            log("Nanquim:", cid, "falante.py não rodou:", (r.stderr or "")[-200:])
    voz = work / "voz.json"   # quem fala pela voz contra o mapa do episódio: manda no recorte; a boca fica de reserva (09/11/2026)
    voz.unlink(missing_ok=True)
    mapa = mapa_do_episodio(W.parent)
    if mapa:
        try:
            r = subprocess.run([sys.executable, str(AQUI / "falante.py"), str(base), "--voz", "--mapa", str(mapa), "--json", str(voz)],
                               capture_output=True, text=True, timeout=1500)
            if json.loads(voz.read_text(encoding="utf-8")).get("modo") != "mapa":
                voz.unlink(missing_ok=True)
        except Exception as e:
            log("Nanquim:", cid, "voz pelo mapa não rodou:", e)
            voz.unlink(missing_ok=True)
    try:
        med = json.loads(fal.read_text(encoding="utf-8"))
        fora = fora_dos_planos(med.get("planos"), dur, confia_close=True) or 0
    except (OSError, ValueError):
        med, fora = None, None
    if fora is not None and fora >= FORA_TUDO and not c.get("ajuste") and not (estilo or {}).get("teste"):
        raise SemFalante("Não produzido: quem fala não aparece na imagem em {:.0%} do trecho (o vídeo do episódio mostra só quem "
                         "ouve). Escolha outro trecho.".format(fora))
    pal = work / "nanquim_palavras.json"
    pal.write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    ws = nanquim.palavras_do(pal)
    ajuste = ""
    if c.get("ajuste") and roteiro.exists():
        ajuste = ("\nAJUSTE PEDIDO PELO EDITOR (o corte já foi feito; mude SÓ isto e mantenha o resto do plano anterior):\n"
                  + texto_itens(itens_ajuste(c["ajuste"])) + "\nPLANO ANTERIOR:\n" + roteiro.read_text(encoding="utf-8")[:4000] + "\n")
    prompt = (PLANO_NANQUIM.replace("%%CID%%", cid).replace("%%EPISODIO%%", ep["nome"]).replace("%%DUR%%", "{:.1f}".format(dur))
              .replace("%%TITULO%%", c["titulo"]).replace("%%MOTIVO%%", c.get("motivo") or "(nenhum)").replace("%%AJUSTE%%", ajuste)
              .replace("%%FRASES%%", nanquim.texto_frases(ws)))
    tipo = "inspirador" if re.search(r"\[\s*INSPIRADOR", c.get("motivo") or "", re.I) else "reflexivo"   # decidido na seleção
    prompt = prompt.replace("%%TIPO%%", tipo.upper() + (" (termina na conquista: cor de filme, palavra grande em destaque roxo, trilha épica)"
                                                         if tipo == "inspirador" else " (termina na reflexão: P&B, trilha contida)"))
    passo("Palavras-chave e trilha (Nanquim)")
    r = json_final(claude(prompt, work, "sonnet", ao_passo=passo, limite=600))
    if not isinstance(r.get("blocos"), list):
        raise Falhou("o plano do Nanquim veio sem os blocos da legenda")
    clima = r.get("clima") if r.get("clima") in ("queda", "virada", "conselho") else "conselho"
    clima_trilha = "epico" if tipo == "inspirador" else "triste"   # pastas do time: épicas/inspiradoras × tristes/dramáticas
    try:
        virada = min(max(0.0, float(r.get("virada"))), dur)
    except (TypeError, ValueError):
        virada = dur * 0.7
    emendas, acc = [], 0.0
    for a, b in rg[:-1]:
        acc += b - a
        emendas.append(round(acc, 3))
    plano = {"video": str(base), "palavras": str(pal), "saida": str(W / "saida" / "{}.mp4".format(cid)), "duracao": dur,
             "emendas": emendas, "blocos": r["blocos"], "virada": virada, "clima": clima, "tipo": tipo, "arroba": arroba_do_estilo(estilo),
             "falante": str(fal) if med else None, "voz": str(voz) if voz.exists() else None, "trilha": _trilha_nanquim(W, cid, clima_trilha, c.get("ordem")),
             "lados": lados_pedidos(itens_ajuste(c["ajuste"])) if c.get("ajuste") else []}   # lado pedido pelo editor manda no recorte
    roteiro.write_text(json.dumps(plano, ensure_ascii=False, indent=1), encoding="utf-8")
    (W / "saida").mkdir(exist_ok=True)
    rodar("Render do Nanquim", [AQUI / "nanquim.py", roteiro], tempo=3600)
    final = W / "saida" / "{}.mp4".format(cid)
    previa = W / "saida" / "{}_preview.mp4".format(cid)
    if not final.exists():
        raise Falhou("o motor do Nanquim não gerou saida/{}.mp4".format(cid))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(final), "-vf", "scale=720:-2", "-c:v", "libx264", "-crf", "26",
                    "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(previa)], timeout=1200)
    leg = (r.get("legenda_post") or "").strip()
    tr_us = json.loads(roteiro.read_text(encoding="utf-8")).get("trilha") or {}
    if tr_us:   # a trilha vai registrada no relatório do corte (nome, fonte, licença e de onde ela começa)
        (pasta / "trilha.txt").write_text("{titulo} ({id}) · {licenca} · {url} · começa em {ini} s · clima {clima}".format(
            titulo=tr_us.get("titulo"), id=tr_us.get("id"), licenca=tr_us.get("licenca"), url=tr_us.get("url"),
            ini=tr_us.get("ini_usado"), clima=clima) + " · tipo " + tipo.upper(), encoding="utf-8")
    if leg:
        (pasta / "legenda_post_ia.txt").write_text(leg, encoding="utf-8")
    base.unlink(missing_ok=True)   # ~1 GB por corte; o disco do servidor anda cheio
    log("Nanquim:", cid, tipo.upper(), "clima", clima, "· trilha", tr_us.get("titulo"), "· quem fala fora da imagem:",
        "{:.0%}".format(fora) if fora is not None else "não medido")
    return final, (previa if previa.exists() else final)


PRODUCAO_REEL = """Você é o FabI.Ano, o editor de reels da Cardápio Web na esteira do CW Studios, sem ninguém olhando: não pergunte nada,
decida e siga. Valem as regras e lições do time e o pedido abaixo.
Reel {cid} "{titulo}": o material gravado está em {bruto} (a câmera e, se houver, a gravação de tela do OBS); veja {material}.
Transcrição da fala com tempo por palavra: {transc} (texto em {transc_txt}).
{ajuste}{higgs}
Pasta de trabalho: {pasta}. Arquivos da marca (telas do sistema, logos e vinhetas, trilhas, sons, fundos, mascote) em
{biblioteca} (só leitura).

ESTILO DE EDIÇÃO:
{receita}

NÃO altere os arquivos do estilo (scripts, receita): use como estão. Se algo do estilo estiver errado, diga no "motivo";
quem muda o estilo é o time, pela Oficina (✨ Melhorar).
PARA SER RÁPIDO (vale por cima da receita):
- Rode os scripts do estilo com "python3 script.py ..." (sem -I): a transcrição deles vai para a Groq, como no podcast.
- Revisão das legendas (obrigatória): assim que a transcrição palavra por palavra do estilo estiver pronta (ex.: palavras.json depois
  do "analisar") e ANTES do plano/montagem, rode: python3 {legendas} revisar <arquivo de palavras> --pontuar --contexto "{titulo}"
  no arquivo que o plano lê (no reel.py: analise.json) (corrige marcas, nomes e termos pelo dicionário do time e põe vírgula, ponto
  e interrogação; o tempo das palavras não muda).
PADRÃO DO TIME PARA TODO REEL (Felipe, 01/12/2026; vale por cima da receita e dos aprendizados do estilo):
- Legenda COM pontuação correta (vírgula, ponto final, interrogação): é o --pontuar acima. Não tire a pontuação depois.
- Cortes menos agressivos, sem palavra cortada no meio, e zoom leve (no máximo 1,12x): logo depois do "plano" do estilo e ANTES das
  cenas e do "montar", rode: python3 {padrao} plano <pasta de trabalho do estilo> (regrava plano.json e linha_do_tempo.txt).
  Se rodar o "plano" de novo, rode este passo de novo.
- O final é SÓ a vinheta da Cardápio Web (o "Final CW" do montar): nenhum take do vídeo depois da fala, por cima ou no lugar dela.
  A conferência compara o fim do reel com a vinheta e marca defeito se não bater.
- Resolução: TUDO em 1080x1920 (--res 1080x1920), inclusive o final: é o máximo que Instagram e TikTok mostram e o render
  sai 3–4x mais rápido. Não renderize em 4K (2160x3840), mesmo que a receita diga.
- Não escreva compositor nem mixador próprio: o montar do estilo (com o edicao.json) faz corte, efeitos, trilha e mix. Script próprio
  só se o montar não tiver o recurso, e diga no "motivo".
- Não grave memória, anotações nem arquivos de aprendizado: só o vídeo e o JSON da resposta.
"""
RESPOSTA_REEL = """
Responda APENAS com JSON: {"aprovado": true|false, "motivo": "uma linha", "legenda_post": "legenda curta para o post",
"final": "caminho do vídeo final", "previa": "caminho de uma prévia leve (pode ser o próprio final)"}"""
RESPOSTA_MONTAGEM = """
Responda APENAS com JSON: {"montagem": "caminho do vídeo montado (só a fala, sem legenda, pílulas, cartões, SFX nem vinheta)",
"palavras": "caminho das palavras da montagem com tempo, se a receita gerar", "motivo": "uma linha"}
Se esta receita NÃO separa a montagem do resto (um script só faz tudo), não faça nada e responda {"montagem": null, "motivo": "por quê"}."""
RESPOSTA_PLANO = """
Responda APENAS com JSON: {"plano": "caminho do plano do reel que você mudou", "motivo": "uma linha: o que mudou"}"""
ETAPA_MONTAGEM = """ETAPA 1 DE 2 (só esta agora): transcrição, revisão das legendas, LIMPEZA DE TAKES e MONTAGEM, até o vídeo montado só com a
fala da pessoa da câmera. NÃO faça o plano visual (legenda na tela, pílulas, cartões, tela do sistema, CTA, vinheta) nem o render final:
isso é a etapa 2, depois que a montagem for conferida.
"""
CORRIGE_MONTAGEM = """ETAPA 1 DE 2, CORREÇÃO: a conferência MEDIU estes defeitos na montagem {montagem} (tempo em segundos da montagem):
{defeitos}
Corrija na limpeza de takes e nas emendas, partindo do que já existe na pasta; não mude o que está certo e não faça a etapa 2.
"""
ETAPA_RESTO = """ETAPA 2 DE 2: a montagem já foi feita e CONFERIDA: {montagem} (palavras com tempo: {palavras}). NÃO refaça transcrição,
limpeza nem montagem: parta dela e faça o resto da receita (plano visual, render, conferência).{pendente}
"""
AJUSTE_REEL_PLANO = """AJUSTE PEDIDO PELO EDITOR (o reel já foi feito e aprovado em todo o resto). Mude SÓ estes itens, no trecho dito:
{itens}
{prints}
Mexa só no PLANO do reel ({plano}) e nos arquivos que ele usa; NÃO renderize agora (o render é o passo seguinte). O que não está na lista
fica IGUAL: o código desfaz mudança fora das áreas e dos momentos pedidos.
"""
RENDER_REEL = """RENDER DO AJUSTE: o plano {plano} já está com o ajuste pedido e conferido. Renderize o reel a partir dele EXATAMENTE como está
(rascunho primeiro; final na qualidade da receita UMA vez). Não mude o plano, a montagem nem as legendas.
"""


def subir_previa(arq, corte):
    """Prévia leve (540x960) no bucket "previas", para o player da página. Devolve o caminho no bucket."""
    import urllib.request
    leve = arq.with_name(arq.stem + "_web.mp4")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(arq), "-vf", "scale=540:-2", "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "28", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(leve)], check=True)
    caminho = "{}/{}-{}.mp4".format(corte["lote_id"], corte["id"], os.urandom(4).hex())
    import kit
    r = kit._funcao({"acao": "previa", "caminho": caminho})
    req = urllib.request.Request(r["url"], data=leve.read_bytes(), method="PUT", headers={"Content-Type": "video/mp4", "x-upsert": "true"})
    with urllib.request.urlopen(req, timeout=300):
        pass
    return caminho


BIBLIOTECA_CW = DRIVE / "CW Cast - Cortes" / "3. BIBLIOTECA" / "Cardápio Web"
PREVIAS_DRIVE = DRIVE / "CW Cast - Cortes" / "2. PARA APROVAR" / "Prévias da IA (Titeu e FabI.Ano)"
# scripts dos estilos (ex.: reel.py do Fabiano) acham o Drive e a biblioteca por estas variáveis
os.environ.setdefault("CW_DRIVE", str(DRIVE))
os.environ.setdefault("CW_BIBLIOTECA", str(BIBLIOTECA_CW))
# transcrição dos scripts dos estilos (faster_whisper) vai para a Groq, como no podcast; vale para "python3 script.py" (não para "python -I")
os.environ["CW_SCRIPTS"] = str(AQUI)
os.environ["PYTHONPATH"] = os.pathsep.join([str(AQUI / "groq_whisper")] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p])


def produzir(item):
    _CONSUMO.dados = {}
    try:
        _produzir(item)
    except Parado as e:   # a página já marcou o corte (pausado/excluído); não vira erro
        log(str(e), "— Claude e render encerrados")
    finally:   # o que o Claude gastou neste corte vai para o relatório dos agentes
        dados, _CONSUMO.dados = _CONSUMO.dados, None
        if dados:
            try:
                srv("consumo", id=item["corte"]["id"], dados=dados)
            except Exception as e:
                log("consumo do corte", item["corte"]["id"], "não foi:", e)


TROCA_TRECHO = """Você escolhe UM trecho novo para um corte da esteira do CW Studios (CW Cast). O trecho anterior deste corte não serviu:
%%MOTIVO%%
Nesta pasta estão transcricao.txt (linhas com [hh:mm:ss]) e transcricao.json (tempo por palavra). Título do corte anterior: %%TITULO%%.
Escolha outro momento do MESMO episódio, no mesmo formato, que NÃO se sobreponha a nenhum destes trechos (segundos):
%%USADOS%%
Prefira um trecho em que quem fala é a pessoa que aparece na imagem (o convidado contando a própria história) e que a fala
seja de uma pessoa só do começo ao fim. Confira os tempos exatos em transcricao.json. Começa e termina em frase completa.
%%CRITERIO%%
Responda APENAS com JSON: {"titulo": "...", "inicio": segundos, "fim": segundos, "gancho": "primeira frase", "motivo": "..."}"""


def _usados_no_episodio(ep, lote, W, extra=()):
    """Trechos do episódio que não podem ser repetidos: dos outros canais (central) + os deste lote (transcrições já feitas)."""
    usados = [[float(a), float(b)] for a, b in (srv("trechos_usados", episodio=ep["id"], lote=lote["id"]) or []) if b is not None] if ep else []
    for tr in (W / "work").glob("l{}c*/transcript.json".format(lote["id"])):
        try:
            rg = json.loads(tr.read_text(encoding="utf-8")).get("ranges") or []
            if rg:
                usados.append([float(rg[0][0]), float(rg[-1][1])])
        except (OSError, ValueError, TypeError, IndexError):
            pass
    return usados + [list(x) for x in extra]


def trocar_trecho(c, lote, ep, estilo, W, motivo, tentados):
    """Corte barrado (quem fala não aparece): o Claude escolhe outro trecho do episódio, a esteira confere quem fala nele e grava
    no corte. Devolve o corte com o trecho novo, ou None se não achou (Felipe, 05/11/2026: "deveria procurar outro corte já")."""
    pasta = BASE / str(ep["id"])
    usados = _usados_no_episodio(ep, lote, W, tentados)
    criterio = SELECAO_NANQUIM.format(n=1) if formato_nanquim(estilo) else "Mesmo critério do canal: gancho forte, faz sentido sozinho, 25 a 90 s."
    prompt = (TROCA_TRECHO.replace("%%MOTIVO%%", motivo).replace("%%TITULO%%", c.get("titulo") or "")
              .replace("%%USADOS%%", json.dumps(usados)).replace("%%CRITERIO%%", criterio))
    try:
        r = json_final(claude(prompt, pasta, "sonnet", limite=900))
        ini, fim = float(r["inicio"]), float(r["fim"])
    except Exception as e:
        log("troca de trecho do corte", c["id"], "não saiu:", e)
        return None
    if fim - ini < 15 or any(ini < b and fim > a for a, b in usados):
        log("troca de trecho do corte", c["id"], "veio sobreposta ou curta:", ini, fim)
        return None
    bruto = next(pasta.glob("bruto.*"), None)
    fora = checar_falante(bruto, ini, fim, confia_close=formato_nanquim(estilo)) if bruto else None
    if fora is not None and fora >= FORA_TUDO:
        log("troca de trecho do corte", c["id"], "também com quem fala fora:", ini, fim)
        tentados.append((ini, fim))
        return None
    novo = dict(c, titulo=(r.get("titulo") or c["titulo"])[:200], inicio=ini, fim=fim, gancho=r.get("gancho") or "",
                motivo="↻ trecho trocado (o anterior: quem fala não aparecia). " + (r.get("motivo") or ""))
    srv("corte_trecho", id=c["id"], titulo=novo["titulo"], inicio=ini, fim=fim, gancho=novo["gancho"], motivo=novo["motivo"])
    log("corte", c["id"], "trocou de trecho:", c.get("inicio"), "→", ini, "-", fim, novo["titulo"])
    return novo


def _produzir(item):
    c, lote, ep, estilo = item["corte"], item["lote"], item["episodio"], item.get("estilo")
    pasta = BASE / str(ep["id"]) / "lote-{}".format(lote["id"]) / "corte-{:02d}".format(c["ordem"])
    pasta.mkdir(parents=True, exist_ok=True)
    def passo(t):   # andamento na página; falha momentânea da central não derruba o corte
        try:
            r = srv("corte", id=c["id"], etapa=t)
        except Exception as e:
            log("andamento do corte", c["id"], "não foi:", e)
            return
        if isinstance(r, dict) and r.get("parar"):   # pausado ou excluído na página
            raise Parado("corte {} parado pela produção".format(c["id"]))
    try:
        sincronizar_estilos()
        if ep.get("linha") == "reels":
            produzir_reel(item, pasta, passo)
            return
        garantir_bruto(ep)
        bruto = next((BASE / str(ep["id"])).glob("bruto.*"))
        ini, fim = max(0.0, float(c["inicio"]) - 1), float(c["fim"]) + 1
        segs = json.loads((BASE / str(ep["id"]) / "transcricao.json").read_text())
        palavras = [{"p": w["p"], "i": round(w["i"] - ini, 2), "f": round(w["f"] - ini, 2)}
                    for s in segs for w in s.get("palavras") or [] if ini <= w["i"] <= fim]
        (pasta / "palavras.json").write_text(json.dumps(palavras, ensure_ascii=False))
        extra, w = [], ""
        if estilo and "## EPISÓDIO" in (estilo.get("receita") or ""):
            W = garantir_pasta_estilo(ep, estilo)
            extra, w = [W], "\nPasta de trabalho do episódio neste estilo (W): {} (já preparada na seleção)".format(W)
        else:   # estilos simples trabalham num trecho já cortado
            passo("cortando o trecho do 4K")
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(ini), "-i", str(bruto), "-t", str(fim - ini),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-c:a", "aac", "-b:a", "192k", str(pasta / "trecho.mp4")], check=True)
            w = "\nNa pasta do corte: trecho.mp4 (com 1 s de folga) e palavras.json (tempos a partir do começo do trecho)."
        if _ja_tentou(c):   # tentativa automática: quem produz sabe o que quebrou da outra vez
            w += ("\nA TENTATIVA ANTERIOR DESTE CORTE FALHOU com: " + _motivo_anterior(c)
                  + "\nCorrija a causa (parta dos arquivos que já existem na pasta, se servirem) e não repita o mesmo caminho.")
        cid ="l{}c{:02d}".format(lote["id"], c["ordem"])
        higgs = higgs_do_lote(lote)
        prints = baixar_prints(c, pasta) if c.get("ajuste") else []
        if estilo and estilo.get("motor") == "timeu" and extra:
            try:
                janelas = "" if estilo.get("teste") else (item.get("janelas") or "")   # teste de estilo: usa o mapa de câmeras que já existe
                tentados = []
                while True:
                    try:
                        final, previa = produzir_timeu(c, lote, ep, extra[0], pasta, passo, higgs, janelas, estilo)
                        break
                    except SemFalante as e:   # procura outro trecho do episódio e produz no lugar (até 2 trocas; Titeu também desde 10/11/2026)
                        tentados.append((float(c["inicio"]), float(c["fim"])))
                        if c.get("ajuste") or len(tentados) > 2:
                            raise
                        passo("Trecho sem quem fala na imagem: procurando outro")
                        novo = trocar_trecho(c, lote, ep, estilo, extra[0], str(e), tentados)
                        if not novo:
                            raise
                        c = novo
                        item["corte"] = c
                cid = "l{}c{:02d}".format(lote["id"], c["ordem"])
                leg_ia = pasta / "legenda_post_ia.txt"   # o Breu escreve a legenda do post junto com o roteiro
                entregar_previa(c, final, previa, cid, leg_ia.read_text(encoding="utf-8") if leg_ia.exists() else "", pasta)
                return
            except SemFalante as e:   # nem o trecho original nem os trocados servem: volta para a produção com o motivo, sem render
                log("corte", c["id"], "não produzido:", e)
                srv("corte", id=c["id"], estado="reprovado", erro=("Tentei 2 outros trechos do episódio e nenhum serviu. " if not c.get("ajuste") else "") + str(e)[:440])
                return
            except Falhou as e:   # passo mecânico quebrou: este corte vai pelo modo antigo (o Claude faz tudo)
                if formato_nanquim(estilo):   # o modo Claude sairia no estilo do Titeu: melhor parar com o motivo
                    raise RuntimeError("Nanquim: " + str(e))
                log("motor automático do corte", c["id"], "caiu para o modo Claude:", e)
                (extra[0] / "work" / cid / "qc_grave.json").unlink(missing_ok=True)   # o aviso era do vídeo do automático, não do que o Claude vai fazer
                passo("modo Claude (o automático parou em: {})".format(str(e)[:80]))
        texto = claude(PRODUCAO.format(cid=cid, inicio=float(c["inicio"]), fim=float(c["fim"]), bruto=bruto,
                                       transc=BASE / str(ep["id"]) / "transcricao.json", titulo=c["titulo"], gancho=c.get("gancho") or "",
                                       ajuste=("AJUSTE PEDIDO PELO EDITOR (este corte já foi produzido e aprovado em todo o resto):\n"
                                               + texto_itens(itens_ajuste(c["ajuste"])) + "\n"
                                               "Não refaça do zero: parta do plan.json e dos arquivos que já existem para este corte e mude SÓ esses itens, "
                                               "no trecho dito. Headline, gancho, imagens, b-roll, enquadramento e trechos que não estão na lista ficam IGUAIS. "
                                               "Re-renderize e rode os gates de novo.\n" + texto_prints(prints)) if c.get("ajuste") else "",
                                       higgs="Higgsfield liberado: até {} geração(ões) neste lote (ferramenta cw-studios › gerar).".format(higgs) if higgs else "Higgsfield: não use.",
                                       pasta=pasta, w=w, receita=receita(estilo, "CORTE") if estilo else "Vertical 1080x1920 com legenda e gancho."),
                       pasta, "sonnet", ao_passo=passo, limite=2700, extra_dirs=extra, higgs=higgs, higgs_lote=lote["id"])
        r = json_final(texto)
        final = Path(r.get("final") or "")
        if final and not final.is_absolute():
            final = (extra[0] if extra else pasta) / final
        if not final.is_file():
            nao_saiu(c, r.get("motivo") or "sem vídeo final")
            return
        previa = Path(r.get("previa") or final)
        if not previa.is_absolute():
            previa = (extra[0] if extra else pasta) / previa
        if c.get("ajuste"):
            registrar_conferencia(c, conferir_ajuste(c, final, pasta, prints, passo), cid)
        # o vídeo existe: vai para a prévia mesmo com falhas na conferência automática (ex.: "ombros fora" num close que já está
        # no zoom mínimo), com o motivo como aviso; quem decide é uma pessoa, como nos reels (04/11/2026)
        entregar_previa(c, final, previa if previa.is_file() else final, cid, r.get("legenda_post"), pasta,
                        aviso=None if r.get("aprovado") else (r.get("motivo") or "a conferência automática apontou problemas"))
    except Exception as e:
        log("corte", c["id"], "falhou:", traceback.format_exc()[-600:])
        nao_saiu(c, str(e), estado="erro")


AUTO_TENTATIVAS = 2   # erro ou corte sem vídeo: a esteira corrige e tenta de novo sozinha até 2 vezes antes de parar (Felipe, 10/11/2026)
_MARCA_AUTO = re.compile(r"^↻ tentativa automática (\d+)/\d+: ")


def _ja_tentou(c):
    m = _MARCA_AUTO.match(c.get("erro") or "")
    return int(m.group(1)) if m else 0


def _motivo_anterior(c):
    return _MARCA_AUTO.sub("", c.get("erro") or "")


def nao_saiu(c, motivo, estado="reprovado"):
    """Corte que quebrou ou saiu sem vídeo: volta para a fila com o motivo (a próxima tentativa recebe o motivo para corrigir).
    Esgotadas as tentativas automáticas, fica no estado com o motivo, para uma pessoa decidir."""
    n = _ja_tentou(c) + 1
    if n <= AUTO_TENTATIVAS:
        log("corte", c["id"], "volta para a fila (tentativa automática {}/{}):".format(n, AUTO_TENTATIVAS), motivo[:200])
        time.sleep(60)   # falha passageira (rede, disco, Claude) tem tempo de passar
        srv("corte", id=c["id"], estado="na_fila", etapa="↻ corrigindo e tentando de novo ({}/{})".format(n, AUTO_TENTATIVAS),
            erro=("↻ tentativa automática {}/{}: ".format(n, AUTO_TENTATIVAS) + motivo)[:500])
        return
    srv("corte", id=c["id"], estado=estado,
        erro=(("Tentei {} vezes sozinho. ".format(n) if n > 1 else "") + motivo)[:500])


MODELO_REEL = os.environ.get("CW_MODELO_REEL", "opus")   # o reel decide corte, ritmo e efeitos: o modelo mais forte (sonnet com CW_MODELO_REEL=sonnet)
MODELO_EXECUTA = os.environ.get("CW_MODELO_EXECUTA", "sonnet")   # correção e render do ajuste são execução: o modelo mais rápido
LIMITE_CORRECAO = int(os.environ.get("CW_LIMITE_CORRECAO", "1200"))   # 20 min; passou disso, segue o vídeo de antes com o defeito marcado

REEL_AREAS = {   # área do ajuste -> chaves do plano do reel (cenas-reel.json do Reels-CW-01) que ela pode mudar
    "legenda": {"legenda"}, "fonte": {"legenda"}, "enfase": {"legenda", "camadas"}, "motion": {"camadas", "cenas"},
    "broll": {"cenas"}, "gancho": {"camadas", "cenas", "legenda"}, "enquadramento": {"zooms", "punch", "dinamica"},
    "audio": {"sfx", "vinheta"}, "trilha": {"sfx"},
}


def _no_tempo(x):
    try:
        return float(x.get("t0") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


class TravaReel:
    """Ajuste do reel: fotografa o plano antes e desfaz o que mudar fora das áreas e dos momentos pedidos (como a Trava dos cortes)."""
    def __init__(self, plano, itens):
        self.plano, self.itens, self.areas = Path(plano), itens, areas_do_ajuste(itens)
        self.livres = set().union(*[REEL_AREAS[a] for a in self.areas])
        self.texto_antes = self.plano.read_text(encoding="utf-8")
        self.antes = json.loads(self.texto_antes)
        leg = self.antes.get("legenda") if isinstance(self.antes.get("legenda"), dict) else {}
        arq = leg.get("palavras") if isinstance(leg.get("palavras"), str) else None
        self.pal = (Path(arq) if os.path.isabs(arq) else self.plano.parent / arq) if arq else None
        self.pal_antes = self.pal.read_text(encoding="utf-8") if self.pal and self.pal.is_file() else None
        sem_tempo = any(i["t0"] is None for i in itens)
        self.janelas = None if sem_tempo else [(i["t0"] - 1.5, (i["t1"] if i["t1"] is not None else i["t0"]) + 1.5) for i in itens]

    @staticmethod
    def serve(areas):
        return bool(areas) and set(areas) <= set(REEL_AREAS)

    def aplicar(self):
        try:
            depois = json.loads(self.plano.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.plano.write_text(self.texto_antes, encoding="utf-8")
            return ["plano ilegível (voltou o de antes)"]
        desfeito = []
        for k in set(self.antes) | set(depois):
            if self.antes.get(k) == depois.get(k):
                continue
            if k in self.livres:
                if k in ("camadas", "cenas") and self.janelas and isinstance(self.antes.get(k), list) and isinstance(depois.get(k), list):
                    dentro = lambda x: isinstance(x, dict) and any(a <= _no_tempo(x) <= b or a <= float(x.get("t1") or 0) <= b
                                                                  for a, b in self.janelas)
                    novo = sorted([x for x in depois[k] if dentro(x)] + [x for x in self.antes[k] if not dentro(x)], key=_no_tempo)
                    if novo != depois[k]:
                        depois[k] = novo
                        desfeito.append(k + " fora do momento pedido")
                continue
            if k in self.antes:
                depois[k] = self.antes[k]
            else:
                depois.pop(k, None)
            desfeito.append(k)
        if desfeito:
            self.plano.write_text(json.dumps(depois, ensure_ascii=False, indent=1), encoding="utf-8")
        if "legenda" not in self.livres and self.pal_antes is not None and self.pal.read_text(encoding="utf-8") != self.pal_antes:
            self.pal.write_text(self.pal_antes, encoding="utf-8")
            desfeito.append("palavras da legenda")
        return desfeito


def baixar_liberacoes():
    """Alarmes falsos liberados na Central (botão "não é defeito"): o confere_reel lê de CW_LIBERACOES e não cobra de novo."""
    arq = BASE / ".qc" / "liberacoes.json"
    try:
        libs = srv("qc_liberacoes") or []
        arq.parent.mkdir(parents=True, exist_ok=True)
        gravar_atomico(arq, json.dumps(libs, ensure_ascii=False))
    except Exception as e:   # central sem a ação (SQL não aplicado) ou fora: vale a cópia que já existe
        log("liberações da conferência não vieram:", e)
    os.environ["CW_LIBERACOES"] = str(arq)
    os.environ["CW_QC_SO_AVISO"] = ",".join(sorted(so_aviso_calibrado(arq)))


QC_FIXOS = {"R3", "R4", "R11", "R13"}   # legenda × fala, legenda atrasada, marca e palavrão: nunca viram só aviso


def so_aviso_calibrado(arq, minimo=3, dias=30):
    """(1.82.0) Regra da conferência marcada "não é defeito" 3+ vezes em 30 dias passa a ser só aviso "(confira)" (R8 e R10 já são)."""
    base = {x.strip() for x in (os.environ.get("CW_QC_SO_AVISO_BASE") or "R8,R10").split(",") if x.strip()}
    try:
        libs = json.loads(Path(arq).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    limite = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - dias * 86400))
    conta = {}
    for x in libs if isinstance(libs, list) else []:
        it = str(x.get("item") or "")
        if re.fullmatch(r"R\d+", it) and it not in QC_FIXOS and str(x.get("data") or "") >= limite:
            conta[it] = conta.get(it, 0) + 1
    novos = {k for k, n in conta.items() if n >= minimo}
    if novos - base:
        log("conferência calibrada: viram só aviso", ", ".join(sorted(novos - base)), "(marcados como não é defeito {}+ vezes)".format(minimo))
    return base | novos


def versao_plugin():
    try:
        return json.loads((AQUI.parent / ".claude-plugin" / "plugin.json").read_text()).get("version")
    except (OSError, ValueError):
        return None


def produzir_reel(item, pasta, passo):
    """FabI.Ano em etapas com portões: 1) limpeza e montagem, conferida pelo ouvido; 2) plano visual e render; conferência
    medida no final com uma correção. Ajuste só de plano (legenda, pílulas, cartões, áudio): muda o plano com trava e renderiza
    à parte. Receita que não separa as etapas, ou ajuste no corte: uma chamada só, como antes."""
    inicio = time.time()
    c, lote, ep, estilo = item["corte"], item["lote"], item["episodio"], item.get("estilo")
    cid = "r{}".format(ep["id"])
    higgs = higgs_do_lote(lote)
    prints = baixar_prints(c, pasta) if c.get("ajuste") else []
    base = BASE / str(ep["id"])
    baixar_liberacoes()
    import qc_reel
    # reel: a receita inteira vale (EPISÓDIO = análise do bruto + CORTE = o vídeo), com a pasta da skill do estilo
    skill_est = HOME / ".claude" / "skills" / ("cw-estilo-" + (estilo or {}).get("slug", ""))
    if skill_est.is_dir() and (estilo or {}).get("overrides"):   # versão do estilo com arquivos trocados: cópia própria da skill
        copia = BASE / "estilos" / "skill-{}-v{}".format(estilo["slug"], estilo.get("versao") or 0)
        if copia.exists():
            subprocess.run(["chmod", "-R", "u+w", str(copia)])
        else:
            shutil.copytree(skill_est, copia, symlinks=True)
        aplicar_overrides(copia, estilo["overrides"])
        subprocess.run(["chmod", "-R", "a-w", str(copia)])   # quem produz usa o estilo como está: mudar o estilo é pela Oficina
        skill_est = copia
    rec = ((estilo or {}).get("receita") or "").strip()
    if rec and skill_est.is_dir():
        rec = "A pasta desta skill (\"a pasta desta skill\" na receita) é {}. Use {} como TRAB.\n\n{}".format(skill_est, pasta, rec)
    dirs = [base / "bruto", BIBLIOTECA_CW] + ([skill_est] if skill_est.is_dir() else [])
    # (1.86.0) vídeo dividido em vários cortes: cada um trabalha só no trecho dele
    n_cortes = int(lote.get("quantidade") or 1)
    trecho, sobre = None, ""
    if n_cortes > 1:
        cid += "c{:02d}".format(int(c["ordem"]))
        passo("Separando o trecho do corte")
        trecho = trecho_do_reel(c, base, pasta)
        sobre = ("ESTE REEL É O CORTE {} DE {} TIRADOS DO MESMO VÍDEO: o material em {} já é só o trecho dele (gancho: \"{}\"). "
                 "Edite só esse trecho; os outros momentos do vídeo viram outros reels.\n").format(
                     c["ordem"], n_cortes, trecho["bruto"], (c.get("gancho") or c["titulo"])[:200])
    bruto_qc = trecho["fala"] if trecho else base / "bruto"
    comum = dict(cid=cid, titulo=c["titulo"], bruto=(trecho or {}).get("bruto", base / "bruto"),
                 material=(trecho or {}).get("material", base / "material.txt"), transc=(trecho or {}).get("transc", base / "transcricao.json"),
                 transc_txt=(trecho or {}).get("transc_txt", base / "transcricao.txt"), pasta=pasta, biblioteca=BIBLIOTECA_CW, legendas=AQUI / "legendas.py", padrao=AQUI / "reel_padrao.py",
                 higgs="Higgsfield liberado: até {} geração(ões) (ferramenta cw-studios › gerar).".format(higgs) if higgs else "Higgsfield: não use.",
                 receita=rec or "Reel vertical 1080x1920 no padrão Reels-CW-01 da Cardápio Web.")

    def chamar(instrucao, resposta=RESPOSTA_REEL, limite=5400, modelo=None):
        return json_final(claude(PRODUCAO_REEL.format(ajuste=sobre + instrucao, **comum) + resposta, pasta, modelo or MODELO_REEL, ao_passo=passo,
                                 limite=limite, extra_dirs=dirs, higgs=higgs, higgs_lote=lote["id"]))

    # briefing de quem mandou (WhatsApp: vem nas instruções do lote; Drive: BRIEFING.txt na pasta) = checklist obrigatório
    briefing = (lote.get("instrucoes") or "").strip()
    if not briefing and (base / "bruto" / "BRIEFING.txt").is_file():
        briefing = (base / "bruto" / "BRIEFING.txt").read_text(encoding="utf-8", errors="replace").strip()
    if re.fullmatch(r"edi[cç][aã]o padr[aã]o do estilo", briefing, re.I):
        briefing = ""
    briefing_itens = [x.strip(" -•\t") for x in re.split(r"\n+|;\s*", briefing) if len(x.strip(" -•\t")) >= 3]
    if trecho:   # "fazer 4 a 5 cortes" já foi cumprido na divisão: em cada corte fica só a duração
        briefing_itens = [x for x in map(item_sem_quantidade, briefing_itens) if x]
    pedido_bloco = ("\nPEDIDO DE QUEM MANDOU O VÍDEO (cumpra CADA item; no \"motivo\", um ✅ ou ❌ por item, com o tempo no vídeo; "
                    "item que não deu é ❌ com o porquê, nunca diga que fez o que não fez):\n"
                    + "\n".join("{}. {}".format(i + 1, x) for i, x in enumerate(briefing_itens)) + "\n") if briefing_itens else ""

    def lista(xs, n=12):
        return "\n".join("- " + x for x in xs[:n]) or "- nenhum"

    ajuste = c.get("ajuste")
    itens = itens_ajuste(ajuste) if ajuste else []
    areas = areas_do_ajuste(itens) if ajuste else set()
    plano = qc_reel.mais_novo(pasta, "cenas-reel*.json")
    etapas_arq = pasta / "etapas.json"
    try:
        etapas = json.loads(etapas_arq.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        etapas = {}
    modo, desfeito, r = "inteiro", [], None
    if ajuste and plano and TravaReel.serve(areas):   # ajuste só de plano: muda com trava, renderiza à parte
        modo = "ajuste com trava"
        trava = TravaReel(plano, itens)
        passo("Ajuste do plano: " + ", ".join(sorted(areas)))
        chamar(AJUSTE_REEL_PLANO.format(itens=texto_itens(itens), prints=texto_prints(prints), plano=plano), RESPOSTA_PLANO, limite=2100)
        desfeito = trava.aplicar()
        if desfeito:
            log("ajuste do reel", cid, "desfeito fora do pedido:", ", ".join(desfeito))
        fixo = plano.read_text(encoding="utf-8")
        passo("Render do ajuste")
        r = chamar(RENDER_REEL.format(plano=plano), limite=LIMITE_CORRECAO, modelo=MODELO_EXECUTA)
        if plano.read_text(encoding="utf-8") != fixo:   # o render não pode mudar o plano: volta e avisa
            plano.write_text(fixo, encoding="utf-8")
            r["aprovado"], r["motivo"] = False, "o render mexeu no plano (voltei o plano; confira o vídeo). " + (r.get("motivo") or "")
    elif not ajuste:   # reel novo (ou refeito do zero): montagem conferida antes do plano visual
        a = None if c.get("previa_anterior") else etapas.get("montagem")
        mont = Path(a["arquivo"]) if a and Path(a["arquivo"]).is_file() and Path(a["arquivo"]).stat().st_size == a.get("tam") else None
        if mont is None:
            passo("Etapa 1: limpeza de takes e montagem")
            try:
                ra = chamar(ETAPA_MONTAGEM + pedido_bloco, RESPOSTA_MONTAGEM, limite=3000)
            except RuntimeError as e:   # sem JSON: segue numa chamada só
                log("etapa 1 do reel", cid, "sem resposta, seguindo inteiro:", e)
                ra = {}
            mont = Path(ra["montagem"]) if ra.get("montagem") else None
            mont = (mont if mont.is_absolute() else pasta / mont) if mont else None
            if mont and mont.is_file():
                passo("Conferindo a montagem")
                qa = conferir_montagem_reel(mont, pasta, bruto_qc)
                if qa["graves"]:
                    log("montagem do reel", cid, "com defeito, corrigindo:", "; ".join(qa["graves"])[:400])
                    passo("Montagem com defeito: corrigindo")
                    try:
                        rc = chamar(CORRIGE_MONTAGEM.format(montagem=mont, defeitos=lista(qa["graves"])), RESPOSTA_MONTAGEM, limite=LIMITE_CORRECAO,
                                    modelo=MODELO_EXECUTA)
                        novo = Path(rc.get("montagem") or mont)
                        novo = novo if novo.is_absolute() else pasta / novo
                        mont = novo if novo.is_file() else mont
                    except RuntimeError as e:
                        log("correção da montagem do reel", cid, "sem resposta:", e)
                    qa = conferir_montagem_reel(mont, pasta, bruto_qc)
                etapas["montagem"] = {"arquivo": str(mont), "tam": mont.stat().st_size, "palavras": ra.get("palavras"), "graves": qa["graves"]}
                gravar_atomico(etapas_arq, json.dumps(etapas, ensure_ascii=False, indent=1))
            else:
                if ra.get("montagem") is None and ra:
                    log("receita do reel", cid, "não separa a montagem:", (ra.get("motivo") or "")[:200])
                mont = None
        if mont is not None:
            modo = "em etapas"
            pend = etapas["montagem"].get("graves") or []
            passo("Etapa 2: plano visual e render")
            r = chamar(ETAPA_RESTO.format(montagem=mont, palavras=etapas["montagem"].get("palavras") or "veja na pasta",
                                          pendente=("\nA conferência ainda vê na montagem (corrija se for real): \n" + lista(pend)) if pend else "") + pedido_bloco,
                       limite=4800)
    if r is None:   # uma chamada só (ajuste no corte, pedido sem área, ou receita que não separa as etapas)
        r = chamar(("AJUSTE PEDIDO PELO EDITOR (o reel já foi feito e aprovado em todo o resto; parta do que existe na pasta de "
                    "trabalho e mude SÓ estes itens, no trecho dito; o que não está na lista fica IGUAL):\n"
                    + texto_itens(itens) + "\n" + texto_prints(prints)) if ajuste else pedido_bloco)
    final = Path(r.get("final") or "")
    if final and not final.is_absolute():
        final = pasta / final
    if not final.is_file():
        nao_saiu(c, r.get("motivo") or "sem vídeo final")
        return
    previa = Path(r.get("previa") or final)
    if not previa.is_absolute():
        previa = pasta / previa
    qc = conferir_reel(final, pasta, bruto_qc, passo)
    pedido_itens = [i["pedido"] for i in itens] if ajuste else briefing_itens
    pedido = conferir_pedido_reel(pedido_itens, pasta, final)
    faltou = [x for x in pedido if x["status"] == "nao_feito"]
    sem_tempo = lambda g: re.sub(r"\d+(\.\d+)?", "", g)[:70]   # o mesmo defeito muda de segundo entre a montagem e o final
    ja_tentou = {sem_tempo(g) for g in ((etapas.get("montagem") or {}).get("graves") or [])}
    novos = [g for g in qc["graves"] if sem_tempo(g) not in ja_tentou]
    if qc["graves"] and not novos and not faltou:   # (1.81.0) o mesmo defeito que a correção da montagem não resolveu: não corrige de novo
        log("reel", cid, "defeito repetido da montagem; vai marcado, sem segunda correção")
    corrigiu = bool(novos or faltou)
    if novos or faltou:   # defeito medido ou item do pedido não feito: o FabI.Ano corrige uma vez, na mesma pasta, e mede de novo
        log("reel", cid, "com defeito/pedido faltando, corrigindo:", "; ".join(qc["graves"] + [x["item"] for x in faltou])[:400])
        passo("Conferência achou defeito ou pedido faltando: corrigindo")
        defeitos = qc["graves"] + ["PEDIDO NÃO FEITO (medido): {} — {}".format(x["item"], x["prova"]) for x in faltou]
        guardado = pasta / "_antes_da_correcao.mp4"   # o vídeo pronto não se perde se a correção falhar ou estourar o tempo
        try:
            shutil.copyfile(final, guardado)
        except OSError:
            guardado = None
        try:
            r2 = json_final(claude(CORRIGE_REEL.format(cid=cid, final=final, defeitos=lista(defeitos), avisos=lista(qc["avisos"], 8),
                                                       receita=rec or "Reels-CW-01"),
                                   pasta, MODELO_EXECUTA, ao_passo=passo, limite=LIMITE_CORRECAO, extra_dirs=dirs, higgs=higgs, higgs_lote=lote["id"]))
        except Exception as e:   # (1.80.1) antes o corte inteiro falhava e voltava para a fila do zero (r130907: 45 min perdidos)
            log("correção do reel", cid, "não terminou, segue com o vídeo de antes:", str(e)[:200])
            if guardado and guardado.is_file():
                shutil.copyfile(guardado, final)
            r2 = {"aprovado": False, "motivo": "a correção automática não terminou ({}); vai o vídeo de antes, com os defeitos marcados".format(str(e)[:80])}
        novo = Path(r2.get("final") or final)
        novo = novo if novo.is_absolute() else pasta / novo
        if novo.is_file():
            final = novo
            previa = Path(r2.get("previa") or final)
            previa = previa if previa.is_absolute() else pasta / previa
            r["legenda_post"] = r2.get("legenda_post") or r.get("legenda_post")
            r["aprovado"], r["motivo"] = r2.get("aprovado", r.get("aprovado")), r2.get("motivo") or r.get("motivo")
        qc = conferir_reel(final, pasta, bruto_qc, passo)
        pedido = conferir_pedido_reel(pedido_itens, pasta, final)
    resumo_ped = ""
    if pedido:
        import qc_reel
        resumo_ped = qc_reel.resumo_pedido(pedido)
    if ajuste:   # "atendido" só se nenhum item medido ficou sem fazer (antes valia o olho nos quadros, que não ouve a trilha)
        r_conf = conferir_ajuste(c, final, pasta, prints, passo)
        nao = [x for x in pedido if x["status"] == "nao_feito"]
        if nao:
            r_conf["atendido"] = r_conf["ouvir"] = False
        elif r_conf.get("ouvir") and pedido and all(x["status"] == "feito" for x in pedido):   # o reel mede a trilha item por item
            r_conf["atendido"] = True
        r_conf["motivo"] = ("Pedido item por item:\n" + resumo_ped + "\n" if resumo_ped else "") + (r_conf.get("motivo") or "")
        registrar_conferencia(c, r_conf, cid)
    enviar_folha(c, pasta, qc, modo=modo, corrigiu=corrigiu, desfeito=desfeito, tempo_s=round(time.time() - inicio),
                 montagem=(etapas.get("montagem") or {}).get("graves"), checklist=pedido)
    # o vídeo existe: vai para a prévia mesmo com avisos da conferência automática (quem decide é uma pessoa); defeito medido
    # que sobrou chega marcado "DEFEITO NA CONFERÊNCIA" e não vai sozinho para a Publicação
    avisos = ([] if r.get("aprovado") else [r.get("motivo") or "a conferência automática apontou problemas"]) + qc["avisos"][:3]
    nao_feitos = [x for x in pedido if x["status"] == "nao_feito"]
    if nao_feitos and not ajuste:   # pedido do briefing que não saiu: aviso na prévia (no ajuste ele vai na conferência do pedido)
        avisos = ["PEDIDO NÃO FEITO: " + " | ".join(x["item"][:60] for x in nao_feitos[:3])] + avisos
    entregar_previa(c, final, previa if previa.is_file() else final, cid, r.get("legenda_post"), pasta,
                    aviso="; ".join(avisos) or None, graves=qc["graves"], reel=True)


def enviar_folha(c, pasta, qc, **extra):
    """A folha do reel (aba Reels › Folha): o que a conferência mediu, quantos ajustes, quanto tempo. Sem o SQL novo, só fica local."""
    hist_arq = pasta / "qc_historico.json"
    try:
        hist = json.loads(hist_arq.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hist = []
    hist.append({"ts": time.strftime("%Y-%m-%d %H:%M"), "ajuste": bool(c.get("ajuste")), "graves": len(qc.get("graves") or [])})
    gravar_atomico(hist_arq, json.dumps(hist[-30:], ensure_ascii=False))
    folha = {"versao": versao_plugin(), "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "duracao": qc.get("duracao"),
             "graves": (qc.get("graves") or [])[:20], "avisos": (qc.get("avisos") or [])[:20], "plano": qc.get("plano") or {},
             "ouvido": [{k: x.get(k) for k in ("item", "sev", "t", "obs", "etapa", "texto", "liberado")} for x in (qc.get("ouvido") or [])][:40],
             "bruto": qc.get("bruto"), "bruto_tam": qc.get("bruto_tam"), "ajustes": sum(1 for h in hist if h["ajuste"]),
             "rodadas": len(hist), **extra}
    try:
        srv("qc", id=c["id"], qc=folha)
    except Exception as e:
        log("folha do reel", c["id"], "não foi para a central:", e)


CORRIGE_REEL = """Você é o FabI.Ano corrigindo o reel {cid} que você acabou de editar, sem ninguém olhando: não pergunte nada.
A conferência MEDIU estes defeitos no vídeo final {final} (tempo em segundos do vídeo; entre colchetes, a etapa onde nasce):
{defeitos}
Avisos (corrija se for simples; não são obrigatórios):
{avisos}
Corrija cada defeito NA ETAPA indicada (limpeza de takes, montagem/emenda, legenda, plano visual, mix), partindo dos arquivos que já
existem nesta pasta: não refaça do zero e não mude o que está certo. Siga o mesmo estilo:
{receita}
Depois renderize de novo (rascunho primeiro; final na qualidade da receita UMA vez). Se um defeito for alarme falso (ex.: a palavra existe
no bruto), diga qual e por quê no "motivo".
Responda APENAS com JSON: {{"aprovado": true|false, "motivo": "uma linha", "legenda_post": "legenda curta para o post",
"final": "caminho do vídeo final", "previa": "caminho de uma prévia leve (pode ser o próprio final)"}}"""


def conferir_pedido_reel(itens, pasta, final):
    """o pedido (ajuste ou briefing) item por item, com prova medida; se a medição quebrar, o reel segue sem ela."""
    if not itens:
        return []
    try:
        import qc_reel
        return qc_reel.conferir_pedido(itens, Path(pasta), Path(final))
    except Exception as e:
        log("conferência do pedido não rodou:", e)
        return []


def conferir_montagem_reel(montagem, pasta, bruto):
    try:
        import qc_reel
        return qc_reel.conferir_montagem(Path(montagem), Path(pasta), bruto)
    except Exception as e:
        log("conferência da montagem do reel não rodou:", e)
        return {"graves": [], "avisos": []}


def conferir_reel(final, pasta, bruto, passo):
    """Conferência medida do reel (qc_reel.py): {"graves": [...], "avisos": [...]}. Se ela mesma quebrar, vira aviso e o reel segue."""
    passo("Conferência medida do reel")
    try:
        import qc_reel
        res = qc_reel.conferir(Path(final), Path(pasta), bruto)
        (Path(pasta) / "qc_reel.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        return res
    except Exception as e:
        log("conferência do reel não rodou:", e)
        return {"graves": [], "avisos": ["conferência medida não rodou ({})".format(str(e)[:120])]}


def entregar_previa(c, final, previa, cid, legenda, pasta, aviso=None, graves=None, reel=False):
    """Prévia leve no bucket (player da página) + final no Drive "2. PARA APROVAR/Prévias da IA"; o corte vai para 'previa'."""
    srv("corte", id=c["id"], etapa="Prévia")
    duv, _ = aviso_enquadramento(Path(final).parent.parent / "work" / cid)
    if duv:   # plano aberto sem decisão de quem fala: vai para a prévia com o aviso, em vez de um palpite calado
        aviso = duv + ("; " + aviso if aviso else "")
    try:   # a conferência disse que o pedido não foi atendido: o aviso vem primeiro
        conf = json.loads((Path(final).parent.parent / "work" / cid / "conferencia.json").read_text(encoding="utf-8"))
        if not conf.get("atendido"):
            aviso = ("CONFIRA O SOM DE OUVIDO ({})" if conf.get("ouvir") else "PEDIDO DE AJUSTE NÃO ATENDIDO ({})").format((conf.get("motivo") or "sem motivo").strip()[:220]) + ("; " + aviso if aviso else "")
    except (OSError, ValueError):
        pass
    try:   # defeito grave que sobrou nos gates (legenda fora da fala, palavra cortada): marcado, não entra na aprovação automática
        if graves is None:   # o reel manda os dele; o corte lê o que os gates gravaram
            graves = json.loads((Path(final).parent.parent / "work" / cid / "qc_grave.json").read_text(encoding="utf-8"))
        if graves:
            aviso = "DEFEITO NA CONFERÊNCIA: " + " | ".join(re.sub(r"\s*\(usuário[^)]*\)|\s*->.*$", "", m)[:110] for m in graves[:3]) + ("; " + aviso if aviso else "")
    except (OSError, ValueError):
        pass
    caminho = subir_previa(previa, c)
    PREVIAS_DRIVE.mkdir(parents=True, exist_ok=True)
    # (1.80.2) o número do corte no nome: os reels do mesmo episódio (r<episódio>) se sobrescreviam no Drive
    nome = "{}_c{}_{}{}".format(cid, c["id"], re.sub(r"[^A-Za-z0-9]+", "-", c["titulo"])[:60].strip("-"), final.suffix)
    leve = Path(previa).with_name(Path(previa).stem + "_web.mp4")   # (1.81.0) a prévia leve vai junto: o WhatsApp não baixa o final grande
    if leve.is_file():
        try:
            shutil.copyfile(leve, PREVIAS_DRIVE / (Path(nome).stem + "_web.mp4"))
        except OSError as e:
            log("prévia leve no Drive não foi:", e)
    shutil.copyfile(final, PREVIAS_DRIVE / nome)
    if not legenda:   # legenda do post: modelo barato (OpenRouter), a partir da transcrição do corte
        try:
            import ferramentas_mcp
            t = next(Path(final).parent.parent.glob("work/{}/transcript.txt".format(cid)), None)
            r = ferramentas_mcp.chamar({"acao": "texto", "ferramenta": "openrouter", "modelo": "anthropic/claude-haiku-5.5", "etapa": "textos_post",
                                        "instrucao": ("Escreva a legenda de um Reels da Cardápio Web (sistema para restaurantes e delivery) para este vídeo: "
                                                      "2 a 3 linhas, gancho na primeira, a mesma chamada que o vídeo faz no fim (ex.: comente a palavra), "
                                                      "no máximo 3 hashtags. Só a legenda.") if reel else
                                                     "Escreva a legenda de um Reels do CW Cast (podcast da Cardápio Web para donos de restaurante e delivery) "
                                                     "para este corte: 2 a 3 linhas, gancho na primeira, chamada para ouvir o episódio, no máximo 3 hashtags. Só a legenda.",
                                        "texto": "Título: {}\n\n{}".format(c["titulo"], t.read_text(encoding="utf-8")[:6000] if t else ""), "trabalho": "esteira"}, timeout=120)
            legenda = (r.get("texto") or "").strip()
        except Exception:
            legenda = ""
    cred = next(Path(final).parent.parent.glob("work/{}/creditos.txt".format(cid)), None)   # crédito das fotos livres (CC BY) vai no post
    cred = cred.read_text(encoding="utf-8").strip() if cred else ""
    texto_post = (legenda or c["titulo"]) + ("\n\n" + cred if cred and cred not in (legenda or "") else "")
    (pasta / "legenda_post.txt").write_text(texto_post, encoding="utf-8")
    versao = guardar_versao(Path(final), cid) if Path(final).parent.name == "saida" else None   # o time pode voltar para esta versão
    anterior = {"previa_anterior": c.get("previa"), "arquivo_anterior": c.get("arquivo")} if c.get("ajuste") and c.get("previa") else {}
    srv("corte", id=c["id"], estado="previa", etapa=("esperando aprovação · ⚠ conferência: " + aviso)[:480] if aviso else "esperando aprovação",
        arquivo=str(versao or final), previa=caminho, legenda_post=texto_post[:2200],   # (1.82.0) pacote de postagem: a legenda vai junto com a prévia
        final_drive=str((PREVIAS_DRIVE / nome).relative_to(DRIVE)), **anterior)
    log("corte", c["id"], "em prévia")
    avisar_video_pronto(c, final, cid)


def avisar_video_pronto(c, final, cid):
    """Agentes com gatilho "quando um vídeo fica pronto" (ex.: a Capitu, das capas) recebem o vídeo, o título e a headline."""
    headline, bruto, trechos = "", "", []
    try:   # do plano do corte: a headline e o vídeo bruto (horizontal, sem legenda nem logo gravados) com os trechos usados
        plano = json.loads((Path(final).parent.parent / "work" / cid / "plan.json").read_text(encoding="utf-8"))
        headline = (plano.get("headline") or "").replace("|", " ").strip()
        bruto = plano.get("source") or ""
        tr = json.loads((Path(final).parent.parent / "work" / cid / "transcript.json").read_text(encoding="utf-8"))
        trechos = [[round(float(a), 2), round(float(b), 2)] for a, b in tr.get("ranges") or []]
    except (OSError, ValueError, TypeError):
        pass
    try:
        srv("tarefas_video", chave="{}:{}".format(c["id"], Path(final).name + str(int(Path(final).stat().st_mtime))), entrada={
            "texto": "Vídeo pronto: \"{}\"{}.".format(c["titulo"], " (headline do vídeo: \"{}\")".format(headline) if headline else ""),
            "local": str(final), "titulo": c["titulo"], "headline": headline, "corte_id": c["id"],
            "bruto": bruto, "trechos_do_bruto": trechos})
    except Exception as e:
        log("aviso de vídeo pronto:", e)


def entregar(item):
    """Corte ou reel aprovado na prévia → Publicação (Drive "2. PARA APROVAR", ou "2. PARA APROVAR - Canal 2" no Zeca, + card)."""
    c, ep = item["corte"], item["episodio"]
    reel = ep.get("linha") == "reels"   # FabI.Ano: o reel também vai para a Publicação, na pasta da sprint da Cardápio Web
    try:
        final = Path(c.get("arquivo") or "")
        legenda = Path(BASE / str(ep["id"])).glob("lote-{}/corte-{:02d}/legenda_post.txt".format(c["lote_id"], c["ordem"]))
        leg = next(legenda, None)
        saida = subprocess.run([sys.executable, str(AQUI / "publicar.py"), "enviar", "--arquivo", str(final), "--titulo", c["titulo"][:120],
                                "--legenda", leg.read_text(encoding="utf-8") if leg else c["titulo"], "--episodio", ep["nome"][:120]]
                               + (["--destino", "Instagram Cardapio Web"] if reel else [])
                               + (["--programa", "canal2"] if item.get("canal2") else [])   # Zeca: pasta e aba próprias
                               + (["--programa", "dark"] if item.get("dark") else [])   # Breu: pasta e aba próprias
                               + (["--programa", "nanquim"] if item.get("nanquim") else [])   # Nanquim: pasta e aba próprias
                               + (["--programa", "glautin"] if item.get("glautin") else []),   # Glautin: pasta e aba próprias
                               capture_output=True, text=True, timeout=900)
        m = re.search(r"P-(\d+)", saida.stdout)
        if not m:
            raise RuntimeError("não consegui entregar: " + (saida.stderr or saida.stdout)[-300:])
        srv("corte", id=c["id"], estado="entregue", etapa="na Publicação", publicacao_id=int(m.group(1)))
        log("corte", c["id"], "entregue P-" + m.group(1))
        if not reel:   # (1.84.0) as imagens do corte aprovado entram no banco de imagens como aprovadas
            cid = "l{}c{:02d}".format(c["lote_id"], c["ordem"])
            base = BASE / str(ep["id"])
            work = next(iter(list(base.glob("*/work/" + cid)) + list(base.glob("*/*/work/" + cid))), None)
            if work:
                registrar_aprovadas(work, c, ep.get("linha"))
    except Exception as e:
        log("entrega do corte", c["id"], "falhou:", e)
        srv("corte", id=c["id"], estado="erro", erro=str(e)[:500])


def operario(n, so_ajuste=False):
    """Pega o próximo corte (ajustes primeiro). O operário reservado só pega ajuste, para ele voltar na hora."""
    while True:
        try:
            item = srv("pegar_corte", so_ajuste=so_ajuste)
        except Exception as e:   # qualquer erro da central: espera e tenta de novo (o operário não pode morrer)
            log("operário", n, "central:", e)
            time.sleep(20)
            continue
        if item:
            try:
                produzir(item)
            except Exception:   # nunca deixa o operário morrer calado (o corte voltaria só no próximo reinício)
                log("operário", n, "pegou erro fora do corte:", traceback.format_exc()[-600:])
                time.sleep(10)
        else:
            time.sleep(10)


def entregador():
    """Manda para a Publicação cada corte aprovado, na hora (não espera operário livre)."""
    while True:
        try:
            aprovado = srv("pegar_aprovado")
        except Exception as e:   # qualquer erro da central: espera e tenta de novo (o entregador não pode morrer)
            log("entregador, central:", e)
            aprovado = None
        if aprovado:
            try:
                entregar(aprovado)
            except Exception:
                log("entregador pegou erro:", traceback.format_exc()[-600:])
                time.sleep(15)
        else:
            time.sleep(15)


# ------------------------------------------------------------------------------------------- ⑤ estilos: versões a partir de referências
ESTILISTA = """Você é o Titeu cuidando dos ESTILOS de edição do CW Studios ({linha_txt}), sem ninguém olhando: não pergunte nada, decida.
Pedido de {quem}: {pedido}
Estilo: "{nome}" (versão atual {versao}){base}.
Referências enviadas: {refs}
Na pasta {pasta}:
- RECEITA.md: a receita atual do estilo (como produzir UM vídeo nele: seções ## EPISÓDIO, ## CORTE e ## APRENDIZADOS);
- skill/: cópia EDITÁVEL dos arquivos de texto do pacote do estilo (regras editoriais, critérios, presets de legenda, configurações).
{skill_txt}
Faça a versão nova do estilo:
1. Abra cada referência (são imagens: fotos, prints ou folhas de quadros dos vídeos, com o tempo no nome) e anote o que caracteriza
   a edição: legenda (fonte, tamanho, cor, posição, palavras por vez, destaque), ritmo dos cortes, zoom/punch, gancho, B-roll,
   transições, cores, trilha e sons, o que aparece na tela e quando.
2. Mude RECEITA.md e os arquivos de skill/ para que o estilo produza isso, com valores concretos (tamanhos, cores em hex, tempos,
   posições). Mude só o necessário para atender o pedido. Mantenha as seções e o jeito de produzir (comandos e scripts).
   Se o pedido é sobre COMO o vídeo é cortado ou montado (pausas, repetições, ritmo), ajuste os scripts que já existem em skill/
   (ex.: limites de pausa, detecção de repetição), mantendo os mesmos comandos e saídas; confira com "python3 -m py_compile" e,
   se der, rode o script num material de teste. Não crie scripts novos nem dependa de programa que não está instalado.
   Use só recursos que o pacote já tem (fontes, sons, presets); se a referência pede algo que não existe aqui, use o mais
   próximo e diga nas notas.
3. As regras de processo do time não mudam (aprovação, entrega, onde salvar).
4. Escreva NOTAS.md para o time, em até 10 linhas: o que mudou e o que não deu para fazer igual à referência.
Não renderize nada: o corte de teste é automático.
Responda APENAS com JSON: {{"ok": true, "notas": "o que mudou, em 2 linhas"}}"""


def _baixar_referencias(v, destino):
    """Referências do pedido → arquivos em destino/ (enviadas pela página e links de vídeo públicos)."""
    import urllib.request
    import kit
    destino.mkdir(parents=True, exist_ok=True)
    saida = []
    if v.get("referencias"):
        try:
            links = kit._funcao({"acao": "referencia", "caminhos": v["referencias"]}).get("links") or {}
        except Exception as e:
            log("referências:", e)
            links = {}
        for i, (cam, url) in enumerate(links.items()):
            arq = destino / "ref{}{}".format(i + 1, Path(cam).suffix.lower() or ".bin")
            try:
                with urllib.request.urlopen(url, timeout=300) as r, open(arq, "wb") as f:
                    shutil.copyfileobj(r, f)
                saida.append(arq)
            except OSError as e:
                log("referência", cam, e)
    for i, link in enumerate(v.get("links") or []):
        if not re.match(r"^https?://", link or ""):
            continue
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-playlist", "--max-filesize", "200M", "-f", "mp4[height<=1080]/best[height<=1080]/best",
                            "-o", str(destino / "link{}.%(ext)s".format(i + 1)), link], capture_output=True, text=True, timeout=600)
        achados = sorted(destino.glob("link{}.*".format(i + 1)))
        if achados:
            saida.append(achados[0])
        else:
            log("link de referência", link, (r.stderr or r.stdout)[-200:])
    return saida


def _folhas(video, pasta):
    """Vídeo de referência → 2 folhas de quadros: o começo (gancho, 2 por segundo) e o vídeo inteiro (20 quadros)."""
    dur = ffprobe_dur(video) or 30
    env = dict(os.environ, PATH="/usr/local/bin:" + os.environ.get("PATH", ""))
    folhas = []
    for nome, filtro in (("inicio", "trim=0:5,fps=2,scale=360:-2,tile=5x2"),
                         ("inteiro", "fps={:.4f},scale=300:-2,tile=5x4".format(20.0 / max(dur, 1)))):
        arq = pasta / "{}_{}_{:.0f}s.jpg".format(video.stem, nome, dur)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video), "-vf", filtro, "-frames:v", "1", str(arq)], env=env)
        if arq.exists():
            folhas.append(arq)
    return folhas


def _textos(raiz):
    out = {}
    for f in Path(raiz).rglob("*"):
        rel = f.relative_to(raiz).as_posix()
        if f.is_file() and EDITAVEIS.search(f.name) and f.stat().st_size <= 150_000 and not re.search(r"(^|/)(node_modules|\.git|work|saida|\.originais)/", rel):
            out[rel] = f.read_text(encoding="utf-8", errors="replace")
    return out


def criar_versao(t):
    v, e = t["versao"], t["estilo"]
    pasta = BASE / "estilos" / "v{}".format(v["id"])
    shutil.rmtree(pasta, ignore_errors=True)
    pasta.mkdir(parents=True)
    passo = lambda x: srv("estilo_versao", id=v["id"], etapa=x)
    try:
        sincronizar_estilos()
        passo("baixando as referências")
        refs = _baixar_referencias(v, pasta / "refs")
        imagens = []
        for r in refs:
            if VIDEO.search(r.name) or r.suffix.lower() in (".webm",):
                imagens += _folhas(r, pasta / "refs")
            elif r.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                imagens.append(r)
        # cópia editável dos textos da skill do estilo (ou do estilo de partida), já com os arquivos da versão atual
        skills = HOME / ".claude" / "skills"
        origem = next((d for d in (skills / ("cw-estilo-" + e["slug"]), skills / ("cw-estilo-" + ((t.get("base") or {}).get("slug") or "")))
                       if e.get("tem_pacote") and d.is_dir()), None)
        intocado = _textos(origem) if origem else {}
        (pasta / "skill").mkdir()
        for cam, txt in dict(intocado, **(e.get("overrides") or {})).items():
            (pasta / "skill" / cam).parent.mkdir(parents=True, exist_ok=True)
            (pasta / "skill" / cam).write_text(txt, encoding="utf-8")
        (pasta / "RECEITA.md").write_text(e.get("receita") or "", encoding="utf-8")
        passo("estudando as referências e escrevendo a versão {}".format(v["versao"]))
        texto = claude(ESTILISTA.format(
            linha_txt="reels da Cardápio Web" if e.get("linha") == "reels" else "cortes do CW Cast",
            quem=(v.get("pedido_por") or "o time").split("@")[0], pedido=v.get("pedido") or "(sem texto: siga as referências)",
            nome=e["nome"], versao=e.get("versao_atual") or 0,
            base=(" — estilo novo, criado a partir de \"{}\"".format(t["base"]["nome"]) if t.get("base") and not e.get("versao_atual") else ""),
            refs=", ".join(str(x) for x in imagens) or "nenhuma (só o pedido em texto)", pasta=pasta,
            skill_txt=("A skill completa do estilo (com scripts e arquivos, só para consulta) está em {}.".format(origem) if origem
                       else "Este estilo não tem pacote próprio: a mudança é só na receita.")),
            pasta, "sonnet", ao_passo=passo, limite=1500, extra_dirs=[origem] if origem else [])
        try:
            r = json_final(texto)
        except Exception:
            r = {}   # o que vale é o que ficou escrito em RECEITA.md e skill/
        nova = _textos(pasta / "skill")
        overrides = {k: txt for k, txt in nova.items() if intocado.get(k) != txt}
        if len(json.dumps(overrides)) > 900_000:
            raise RuntimeError("a versão mudou arquivos demais (mais de 900 KB de texto)")
        notas = (pasta / "NOTAS.md").read_text(encoding="utf-8") if (pasta / "NOTAS.md").exists() else (r.get("notas") or "")
        srv("estilo_versao", id=v["id"], receita=(pasta / "RECEITA.md").read_text(encoding="utf-8"), overrides=overrides,
            notas=notas.strip()[:3000], etapa="preparando o corte de teste")
        srv("estilo_teste", id=v["id"])
        log("estilo", e["slug"], "versão", v["versao"], "escrita;", len(overrides), "arquivo(s) trocado(s); corte de teste na fila")
    except Exception as ex:
        log("versão de estilo", v["id"], "falhou:", traceback.format_exc()[-600:])
        srv("estilo_versao", id=v["id"], estado="erro", erro=str(ex)[:900])


CURADOR = """Você cuida das regras de edição de um estilo de cortes de vídeo. Abaixo estão os APRENDIZADOS acumulados (cada linha
veio de um pedido de ajuste do time) e, antes deles, as REGRAS POR TEMA que o estilo já tem.
Junte os aprendizados repetidos ou parecidos numa linha só, tire o que já está dito nas REGRAS POR TEMA, tire o que vale só para um
corte ou um episódio (nomes, frases específicas) e mantenha o que é regra útil. No máximo 8 linhas, curtas, no imperativo, sem
perder nenhuma regra que ainda não esteja nas REGRAS POR TEMA. Responda APENAS com JSON: {"itens": ["...", "..."]}"""
_CURADOR = {"dia": ""}


def curar_aprendizados():
    """Uma vez por dia: estilo com 8+ aprendizados ganha a versão consolidada (a antiga vai para o histórico no Conhecimento)."""
    hoje = time.strftime("%Y-%m-%d")
    if _CURADOR["dia"] == hoje:
        return
    _CURADOR["dia"] = hoje
    try:
        import ferramentas_mcp
        for e in srv("aprendizados_ler", minimo=8) or []:
            r = ferramentas_mcp.chamar({"acao": "texto", "ferramenta": "openrouter", "modelo": "anthropic/claude-sonnet-5.5", "etapa": "curador_estilo",
                                        "instrucao": CURADOR, "trabalho": "curador", "texto": "Estilo: {}\n\n{}".format(e["nome"], e["aprendizados"])}, timeout=180)
            itens = json_final(r.get("texto") or "").get("itens") or []
            if 2 <= len(itens) <= 10:
                srv("aprendizados", estilo_id=e["id"], itens=[str(x)[:400] for x in itens])
                log("curador: aprendizados do estilo", e["nome"], "consolidados em", len(itens), "linhas")
    except Exception as ex:
        log("curador dos aprendizados:", ex)


def estilista():
    """Pedidos de estilo novo/melhoria, um por vez (não atrasa os cortes)."""
    while True:
        try:
            t = srv("estilo_pegar")
            if t:
                criar_versao(t)
                continue
        except Exception as e:
            log("estilista:", e)
        time.sleep(30)


def cmd_rodar():
    BASE.mkdir(parents=True, exist_ok=True)
    escrever_cerca()
    try:
        srv("orfaos")   # o que estava em produção quando o Titeu desligou volta para a fila
    except Exception as e:
        log("órfãos:", e)
    for n in range(OPERARIOS):
        threading.Thread(target=operario, args=(n + 1,), daemon=True).start()
    threading.Thread(target=operario, args=(OPERARIOS + 1, True), daemon=True).start()   # vaga reservada para ajustes
    threading.Thread(target=entregador, daemon=True).start()
    threading.Thread(target=estilista, daemon=True).start()
    try:   # Oficina: skills do sistema (criar/melhorar com teste) e agentes que trabalham sozinhos
        import oficina
        oficina.ligar(sys.modules[__name__])
    except Exception as e:
        log("Oficina não ligou:", e)
    log("esteira ligada:", OPERARIOS, "operários; GPU:", tem_gpu())
    threading.Thread(target=sincronizar_estilos, daemon=True).start()
    ultimo_vigia = 0
    while True:
        try:
            if time.time() - ultimo_vigia > 120:
                ultimo_vigia = time.time()
                vigiar()
                vigiar_reels()
                srv("presos")   # corte parado há 2 h e meia volta para a fila (3 vezes = erro)
                threading.Thread(target=curar_aprendizados, daemon=True).start()   # 1x por dia (a função confere a data)
            t = srv("trabalho")
            if t and t.get("tipo") == "preparar":
                (preparar_reel if (t["episodio"].get("linha") == "reels") else preparar)(t["episodio"])
                continue
            if t and t.get("tipo") == "selecionar":
                selecionar(t["lote"], t["episodio"], t.get("estilo"))
                continue
        except central.ErroCentral as e:
            log("central:", e)
        except Exception:
            log("erro:", traceback.format_exc()[-600:])
        time.sleep(15)


if __name__ == "__main__":
    {"rodar": cmd_rodar, "porteiro": cmd_porteiro}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: sys.exit(__doc__))()
