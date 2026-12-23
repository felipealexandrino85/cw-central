#!/usr/bin/env python3
"""Reels pelo WhatsApp: o lado do Mac, usado pelo agente "FabI.Ano WhatsApp" do OpenBot.

O agente recebe a mensagem no WhatsApp e chama este script; a esteira no servidor não muda (ela lê a pasta do Drive).

  entrar                                    grava o token do editor "Robô WhatsApp" (pergunta sem mostrar; fica só nesta máquina)
  receber  --place P --arquivo F [...] [--titulo T]
                                            guarda os arquivos num rascunho da pessoa (câmera, tela, prints chegam em mensagens separadas)
  briefing --place P --texto T              guarda como a pessoa quer a edição (um item por linha) e devolve o resumo para ela confirmar
  enviar   --place P                        manda o rascunho (e o briefing) para "1. ENVIE AQUI/Reels" no Drive e registra o pedido
  pendentes --saida DIR [--espera 300]      envia rascunhos parados há --espera s e devolve o que avisar no WhatsApp
                                            (prévia pronta, com o vídeo leve em DIR; erro). Depois de postar: avisado --chave
  avisado  --chave K [...]                  marca o aviso como enviado (não repete)
  decidir  --place P (--aprovar | --ajuste TEXTO) [--corte ID]
                                            aprova ou pede ajuste do reel desta pessoa que está esperando aprovação
  estado   --place P                        como estão os reels desta pessoa
  ouvir    --arquivo AUDIO                  transcreve um áudio do WhatsApp (pedido de ajuste falado), na Groq como o podcast
  subir    --dir D                          (sozinho, em segundo plano) manda a pasta direto para o servidor, sem esperar o Drive
  link     --place P                        vídeo grande demais (o OpenBot não baixou): devolve um link da Central para a pessoa subir
                                            o vídeo direto no Drive; o resto segue igual pelo WhatsApp

Saída: sempre JSON numa linha ({"ok": true, ...} ou {"ok": false, "erro": "..."}), com "texto" quando há algo a responder.
P é o id da conversa do WhatsApp (ex.: 5585999990000@s.whatsapp.net); o número sai dele. Só número ligado a um editor ativo
na central (Gestão › WhatsApp) é atendido, e só quem enviou o vídeo decide o próprio reel (a central confere).
"""
import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
import central  # noqa: E402

CASA = Path(os.environ.get("CW_WA_CASA") or Path.home() / ".cw-cortes" / "whatsapp")
CONFIG = CASA / "robo.json"
ESTADO = CASA / "estado.json"
RASCUNHOS = CASA / "rascunhos"
ENTRADA_REL = "CW Cast - Cortes/1. ENVIE AQUI/Reels (câmera + tela)"   # o mesmo ENTRADA_REELS da esteira, a partir da raiz do Drive
COPIANDO_REL = "CW Cast - Cortes/_sistema (não mexer)/WhatsApp (copiando)"
MAX_WA = 15 * 1024 * 1024   # o WhatsApp aceita vídeo de até 16 MB: a prévia leve fica abaixo disso
SUBINDO = CASA / "subindo"   # (1.82.0) cópia que vai direto para o servidor (o Drive continua como reserva)
SERVIDOR = os.environ.get("CW_WA_SERVIDOR", "cw-studios-servidor")
ZONA = os.environ.get("CW_WA_ZONA", "us-central1-a")
PROJETO = os.environ.get("CW_WA_PROJETO", "cw-cast-dashboard")
DIRETO_REMOTO = "/srv/cw-entrada"
FUSO = "America/Sao_Paulo"
CENTRAL_URL = os.environ.get("CW_CENTRAL_URL", "https://felipealexandrino85.github.io/cw-studios-central/")
TIMEOUT_REDE = 20   # (1.87.2) cada chamada à central
PRAZO_PENDENTES = float(os.environ.get("CW_WA_PRAZO") or 50)   # (1.87.2) 'pendentes' responde em menos de 1 min, mesmo com rede ou Drive travados
PRAZO = [None]
ETAPA = ["início"]
PARCIAL = {"acoes": [], "erros": []}
TRAVA = threading.Lock()


def resta():
    return float("inf") if PRAZO[0] is None else PRAZO[0] - time.time()


def saida(**x):
    with TRAVA:
        print(json.dumps(x, ensure_ascii=False), flush=True)
    return 0 if x.get("ok", True) else 1


def estourou():
    """O prazo de 'pendentes' acabou com algo pendurado (rede, Drive): devolve o que já tinha e sai."""
    TRAVA.acquire()
    print(json.dumps({"ok": False, "erro": "tempo esgotado ({:.0f} s) em: {}; tento de novo na próxima volta".format(PRAZO_PENDENTES + 5, ETAPA[0]),
                      "acoes": PARCIAL["acoes"], "erros": PARCIAL["erros"]}, ensure_ascii=False), flush=True)
    os._exit(1)


def ler(arq, padrao):
    try:
        return json.loads(Path(arq).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return padrao


def gravar(arq, dados):
    arq = Path(arq)
    arq.parent.mkdir(parents=True, exist_ok=True)
    tmp = arq.with_name(arq.name + ".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, arq)


def rpc(funcao, **params):
    """Chama a central com o token do robô (não o token pessoal desta máquina)."""
    token = os.environ.get("CW_WA_TOKEN") or ler(CONFIG, {}).get("token")
    if not token:
        raise central.ErroCentral("o robô do WhatsApp ainda não entrou: rode 'wa_reels.py entrar' com o token do editor Robô WhatsApp")
    antes = os.environ.get("CW_CENTRAL_TOKEN")
    os.environ["CW_CENTRAL_TOKEN"] = token
    limite = max(3, min(TIMEOUT_REDE, resta()))
    res = {}

    def chamar():
        try:
            res["ok"] = central.rpc(funcao, timeout=limite, **params)
        except Exception as e:
            res["erro"] = e
    try:   # (1.87.7) teto para a chamada inteira: resposta que pinga aos poucos não segura a volta
        t = threading.Thread(target=chamar, daemon=True)
        t.start()
        t.join(limite + 2)
        if t.is_alive():
            raise central.ErroCentral("timeout de rede: a central não respondeu {} em {:.0f} s".format(funcao, limite))
        if "erro" in res:
            raise res["erro"]
        return res.get("ok")
    finally:
        if antes is None:
            os.environ.pop("CW_CENTRAL_TOKEN", None)
        else:
            os.environ["CW_CENTRAL_TOKEN"] = antes


def numero_de(place, numero=None):
    n = re.sub(r"\D", "", numero or str(place).split("@")[0])
    if not 12 <= len(n) <= 13:
        raise ValueError("não consegui ler o número desta conversa ({})".format(place))
    return n


def variantes(n):
    """Celular brasileiro aparece com e sem o 9 extra: o WhatsApp identifica 558597345896, a gestão cadastra 5585997345896."""
    if n.startswith("55") and len(n) == 12:
        return [n, n[:4] + "9" + n[4:]]
    if n.startswith("55") and len(n) == 13 and n[4] == "9":
        return [n, n[:4] + n[5:]]
    return [n]


def resolver(place, numero=None):
    """(número como está na central, contato) desta conversa; contato None = número sem editor."""
    n = numero_de(place, numero)
    for v in variantes(n):
        c = rpc("cw_wa_contato", p_numero=v)
        if c:
            return v, c
    return n, None


def raiz_drive():
    """Raiz do drive compartilhado neste Mac (a pasta que tem "CW Cast - Cortes")."""
    if os.environ.get("CW_WA_DRIVE"):
        return Path(os.environ["CW_WA_DRIVE"])
    import publicar
    base = publicar.pasta_publicacao()
    if not base:
        raise RuntimeError("não achei o Google Drive do CW Studios neste Mac (o Google Drive para computador está aberto?)")
    return base.parent


def nome_seguro(t, n=40):
    t = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", t or "").strip()
    return re.sub(r"\s+", " ", t)[:n].strip()


def contato(numero):
    c = rpc("cw_wa_contato", p_numero=numero)
    if not c:
        raise PermissionError("número não cadastrado")
    return c


RECUSA = ("Oi! Este número é o robô de reels do CW Studios e só atende o time. Peça para a gestão ligar o seu WhatsApp "
          "na Central (Gestão › Pessoas).")


def cmd_entrar(_a):
    token = getpass.getpass("Token do editor Robô WhatsApp (cw_...): ").strip()
    if not token.startswith("cw_"):
        return saida(ok=False, erro="o token começa com cw_")
    gravar(CONFIG, {"token": token})
    try:
        rpc("cw_wa_status")
    except central.ErroCentral as e:
        CONFIG.unlink(missing_ok=True)
        return saida(ok=False, erro="a central recusou o token: {}".format(e))
    return saida(ok=True, texto="Robô do WhatsApp ligado à central.")


def cmd_receber(a):
    numero, c = resolver(a.place, a.numero)
    if not c:
        return saida(ok=False, recusado=True, texto=RECUSA)
    est = ler(ESTADO, {})
    r = est.setdefault("rascunhos", {}).get(numero) or {"dir": str(RASCUNHOS / numero / time.strftime("%Y%m%d-%H%M%S")), "arquivos": []}
    pasta = Path(r["dir"])
    pasta.mkdir(parents=True, exist_ok=True)
    novos = []
    for f in a.arquivo:
        f = Path(f)
        if not f.is_file():
            return saida(ok=False, erro="arquivo não encontrado: {}".format(f.name))
        destino = pasta / "{:02d}_{}".format(len(r["arquivos"]) + len(novos) + 1, nome_seguro(f.name, 80) or "arquivo")
        shutil.copy2(f, destino)
        novos.append(destino.name)
    primeiro = not r["arquivos"]
    r["arquivos"] += novos
    r.update(place=a.place, nome=c["nome"], ultimo=time.time(), titulo=a.titulo or r.get("titulo"))
    if primeiro:
        r["briefing_pedido"] = time.time()
    est["rascunhos"][numero] = r
    gravar(ESTADO, est)
    nome = c["nome"].split()[0]
    if primeiro and not r.get("briefing"):
        texto = PERGUNTAS.format(nome=nome)
    else:
        texto = "Recebi mais {} arquivo{} ({} no total).{}".format(len(novos), "s" if len(novos) > 1 else "", len(r["arquivos"]),
                                                                    "" if r.get("briefing") else " Me diga como quer a edição (ou *padrão*).")
    return saida(ok=True, nome=c["nome"], arquivos=r["arquivos"], texto=texto)


PERGUNTAS = ("Recebi, {nome}! 🎬 Antes de editar, me conta como você quer esse reel (em uma mensagem ou áudio, só o que importar):\n"
             "1. Tema / gancho (a frase que abre)\n"
             "2. O que cortar e o que manter (ex.: \"não corta as falas\")\n"
             "3. Legenda (sim/não, algum destaque)\n"
             "4. Música e clima (animado, sério, divertido…)\n"
             "5. Algum trecho para acelerar ou câmera lenta (diga o momento)\n"
             "6. Zoom e efeitos (mais, menos, nenhum)\n"
             "7. Final: chamada (comente, siga…) e encerramento da marca\n"
             "8. Duração aproximada\n"
             "9. Quantos cortes tirar deste vídeo (ex.: \"3 cortes\"; sem dizer, sai um reel só)\n"
             "Se tiver mais arquivos (tela do sistema, prints), mande também. Se quiser a edição padrão, responda *padrão*.")


def nome_pedido(r):
    nome = "WA {} {}".format(datetime.now().strftime("%Y-%m-%d %Hh%M"), nome_seguro(r.get("nome"), 30))
    return nome + (" - " + nome_seguro(r["titulo"]) if r.get("titulo") else "")


def cmd_link(a):
    """Vídeo que o OpenBot não baixou (grande demais): link da Central para a pessoa subir direto no Drive."""
    numero, c = resolver(a.place, a.numero)
    if not c:
        return saida(ok=False, recusado=True, texto=RECUSA)
    est = ler(ESTADO, {})
    r = est.setdefault("rascunhos", {}).get(numero) or {"dir": str(RASCUNHOS / numero / time.strftime("%Y%m%d-%H%M%S")), "arquivos": []}
    Path(r["dir"]).mkdir(parents=True, exist_ok=True)
    primeiro = not r["arquivos"] and not r.get("upload")
    r.update(place=a.place, nome=c["nome"], ultimo=time.time(), titulo=a.titulo or r.get("titulo"))
    up = r.get("upload")
    if up and up.get("recebido"):   # um link por reel: o que já subiu fica; mais arquivos vão pelo link do próximo reel
        return saida(ok=True, texto="Já recebi o vídeo pelo link deste reel. Diga *pode* para começar (ou mande mais arquivos pequenos aqui mesmo).")
    if not up:
        nome = nome_pedido(r)
        up = {"codigo": rpc("cw_wa_upload_criar", p_numero=numero, p_nome=nome), "nome": nome}
    r["upload"] = up
    if primeiro:
        r["briefing_pedido"] = time.time()
    est["rascunhos"][numero] = r
    gravar(ESTADO, est)
    link = "{}#enviar/{}".format(CENTRAL_URL, up["codigo"])
    texto = ("Esse vídeo é grande demais para chegar por aqui 📦. Sobe por este link (abre a Central, entra com o seu e-mail da "
             "Cardápio Web e escolhe o vídeo; pode mandar mais de um arquivo):\n{}\nO link vale 2 dias. Quando terminar, eu te aviso aqui.").format(link)
    if primeiro and not r.get("briefing"):
        texto += ("\n\nEnquanto isso, me conta como você quer esse reel (em uma mensagem ou áudio, só o que importar):\n"
                  + PERGUNTAS.format(nome=c["nome"].split()[0]).split("\n", 1)[1])
    return saida(ok=True, link=link, texto=texto)


def cmd_briefing(a):
    numero, c = resolver(a.place, a.numero)
    if not c:
        return saida(ok=False, recusado=True, texto=RECUSA)
    est = ler(ESTADO, {})
    r = est.get("rascunhos", {}).get(numero)
    if not r:
        return saida(ok=False, erro="sem rascunho", texto="Não tenho nenhum vídeo seu esperando. Mande o vídeo do reel aqui primeiro.")
    padrao = re.fullmatch(r"\s*(padr[aã]o|tanto faz|pode ser o padr[aã]o)\s*\.?\s*", a.texto or "", re.I)
    itens = [] if padrao else [x.strip(" -•*\t") for x in re.split(r"\n+|;\s*", a.texto or "") if len(x.strip(" -•*\t")) >= 3]
    r["briefing"] = "\n".join(itens) if itens else "edição padrão do estilo"
    r["briefing_itens"] = itens
    r["ultimo"] = time.time()
    est["rascunhos"][numero] = r
    gravar(ESTADO, est)
    if not itens:
        return saida(ok=True, itens=[], texto="Combinado: edição padrão do estilo. Responda *pode* para começar.")
    return saida(ok=True, itens=itens, texto="Entendi assim:\n" + "\n".join("{}. {}".format(i + 1, x) for i, x in enumerate(itens))
                 + "\n\nResponda *pode* para começar, ou me corrija o que ficou errado.")


class EsperandoLink(RuntimeError):
    pass


def _enviar(est, numero):
    r = est["rascunhos"][numero]
    pasta = Path(r["dir"])
    up = r.get("upload")
    if up:   # (1.85.0) vídeo que subiu pelo link da Central: a pasta já está no Drive, em "WhatsApp (copiando)"
        if not up.get("recebido"):
            raise EsperandoLink("o vídeo do link ainda não foi enviado")
        remoto = raiz_drive() / COPIANDO_REL / up["nome"]
        if not remoto.is_dir() or not any(f.is_file() for f in remoto.iterdir()):
            raise EsperandoLink("o vídeo do link ainda está chegando no Drive deste Mac")
    elif not pasta.is_dir() or not any(pasta.iterdir()):
        est["rascunhos"].pop(numero, None)
        raise RuntimeError("não há arquivos guardados para enviar")
    nome = up["nome"] if up else nome_pedido(r)
    rel = "{}/{}".format(ENTRADA_REL, nome)
    destino = raiz_drive() / rel
    if destino.exists():
        raise RuntimeError("já existe a pasta {}".format(nome))
    briefing = r.get("briefing") or ""
    rpc("cw_wa_registrar", p_numero=numero, p_pasta=rel, p_briefing=briefing or None)   # registra antes: a esteira pode achar a pasta logo
    if briefing:   # o pedido vai junto na pasta (a esteira lê também, se a central não tiver)
        pasta.mkdir(parents=True, exist_ok=True)
        (pasta / "BRIEFING.txt").write_text(briefing + "\n", encoding="utf-8")
    tmp = raiz_drive() / COPIANDO_REL / nome   # copia fora da entrada e move pronta: a esteira nunca vê a pasta pela metade
    tmp.parent.mkdir(parents=True, exist_ok=True)
    if up:   # o que veio pelo link já está em tmp: junta os arquivos daqui (prints, briefing) e move
        for f in pasta.iterdir() if pasta.is_dir() else []:
            if f.is_file():
                shutil.copy2(f, tmp / f.name)
        os.replace(tmp, destino)
        shutil.rmtree(pasta, ignore_errors=True)
        try:
            rpc("cw_wa_upload_usado", p_codigo=up["codigo"])
        except central.ErroCentral:
            pass
    else:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(pasta, tmp)
        os.replace(tmp, destino)
        subir_direto(pasta, rel)
    est["rascunhos"].pop(numero, None)
    est.setdefault("pedidos", {})[rel] = {"numero": numero, "place": r["place"], "nome": r.get("nome"), "titulo": r.get("titulo"),
                                         "criado": time.time()}
    return nome


def gcloud():
    return shutil.which("gcloud") or "/opt/homebrew/bin/gcloud"


def subir_direto(pasta, rel):
    """Move o rascunho para "subindo" e manda para o servidor em segundo plano (o agente não espera). Falhou: o Drive leva."""
    slug = "wa-{}-{}".format(time.strftime("%Y%m%d-%H%M%S"), re.sub(r"\D", "", Path(pasta).parent.name)[-4:] or "x")
    alvo = SUBINDO / slug
    try:
        alvo.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(pasta), str(alvo))
        (alvo / ".drive").write_text(rel, encoding="utf-8")
        log = open(CASA / "subir.log", "a")
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "subir", "--dir", str(alvo)], stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        shutil.rmtree(pasta, ignore_errors=True)
        shutil.rmtree(alvo, ignore_errors=True)


def cmd_subir(a):
    """gcloud scp pelo túnel do Google (IAP) para /srv/cw-entrada/.tmp-<slug>; só depois de inteira vira <slug> com .pronto."""
    d = Path(a.dir)
    if not d.is_dir() or d.parent != SUBINDO:
        return saida(ok=False, erro="pasta fora de subindo")
    base = [gcloud(), "compute", "--project", PROJETO]
    alvo = "{}/{}".format(DIRETO_REMOTO, d.name)
    inicio = time.time()
    try:
        subprocess.run(base + ["scp", "--zone", ZONA, "--tunnel-through-iap", "--recurse", "--quiet", str(d),
                               "{}:{}/.tmp-{}".format(SERVIDOR, DIRETO_REMOTO, d.name)], check=True, timeout=3600, capture_output=True)
        subprocess.run(base + ["ssh", SERVIDOR, "--zone", ZONA, "--tunnel-through-iap", "--quiet", "--command",
                               "mv {r}/.tmp-{n} {a} && chmod -R a+rwX {a} && touch {a}/.pronto".format(r=DIRETO_REMOTO, n=d.name, a=alvo)],
                       check=True, timeout=300, capture_output=True)
        print(time.strftime("%Y-%m-%d %H:%M:%S"), d.name, "no servidor em {:.0f} s".format(time.time() - inicio), flush=True)
        return saida(ok=True)
    except (subprocess.SubprocessError, OSError) as e:   # servidor desligado, sem rede: a pasta do Drive chega do jeito de sempre
        err = getattr(e, "stderr", b"") or b""
        print(time.strftime("%Y-%m-%d %H:%M:%S"), d.name, "não subiu direto:", str(e)[:200], err.decode(errors="replace")[-300:], flush=True)
        return saida(ok=False, erro="não subiu direto (o Drive leva)")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def info():
    try:
        return rpc("cw_wa_info") or {}
    except central.ErroCentral:   # SQL da 1.82.0 ainda não aplicado: sem previsão
        return {}


def hora(ts):
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts, ZoneInfo(FUSO)).strftime("%Hh%M")


def _ts(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def previsao(inf, corte=None, novo=False):
    """Hora prevista da prévia, pela mediana dos últimos reels e pela fila (3 operários). None = sem dado."""
    media = float(inf.get("media_s") or 0)
    if not media or not inf.get("ligado"):
        return None
    fila = inf.get("fila") or []
    ondas = lambda n: (n + int(inf.get("produzindo") or 0)) // 3
    agora = time.time()
    if novo:
        return agora + float(inf.get("preparo_s") or 300) + media * (1 + ondas(len(fila)))
    if not corte:
        return None
    if corte.get("estado") == "produzindo":
        ini = _ts(corte.get("iniciado")) or agora
        return max(agora + 300, ini + media)
    if corte.get("estado") == "na_fila":
        pos = fila.index(corte["id"]) if corte["id"] in fila else len(fila)
        return agora + media * (1 + ondas(pos))
    return None


DESLIGADO = "O servidor de edição está desligado agora (ele liga às 7h30, de segunda a sexta). Seu reel começa assim que ele ligar."


def texto_inicio(inf):
    if inf and not inf.get("ligado"):
        return "Recebido! " + DESLIGADO
    p = previsao(inf, novo=True) if inf else None
    return "Começando! O FabI.Ano vai editar e eu te mando a prévia aqui para você aprovar." + (
        " Previsão: por volta das {}.".format(hora(p)) if p else "")


def cmd_enviar(a):
    est = ler(ESTADO, {})
    numero = next((v for v in variantes(numero_de(a.place, a.numero)) if v in est.get("rascunhos", {})), numero_de(a.place, a.numero))
    if numero not in est.get("rascunhos", {}):
        return saida(ok=False, erro="sem arquivos", texto="Não tenho nenhum vídeo seu esperando. Mande o vídeo do reel aqui.")
    try:
        nome = _enviar(est, numero)
    except EsperandoLink as e:
        est["rascunhos"][numero]["pode"] = True   # começa sozinho assim que o vídeo chegar
        gravar(ESTADO, est)
        return saida(ok=True, esperando=True, texto="Combinado! Começo assim que o vídeo do link chegar ({}).".format(e))
    finally:
        gravar(ESTADO, est)
    return saida(ok=True, pasta=nome, texto=texto_inicio(info()))


def _video_leve(origem, destino):
    dur = None
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(origem)],
                           capture_output=True, text=True, timeout=120)
        dur = float(r.stdout.strip())
    except (ValueError, subprocess.TimeoutExpired):
        pass
    kbps = int(min(1500, max(250, (MAX_WA * 8 / 1000) / max(dur or 90, 1) * 0.85 - 64)))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(origem), "-vf", "scale=540:-2", "-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", "{}k".format(kbps), "-maxrate", "{}k".format(kbps), "-bufsize", "{}k".format(2 * kbps), "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(destino)], check=True, timeout=900)
    if destino.stat().st_size > MAX_WA:
        raise RuntimeError("a prévia leve passou de 15 MB")
    return destino


def _leve_em_segundo_plano(origem, destino):
    parcial = destino.with_name(destino.stem + ".parcial.mp4")
    if parcial.exists() and time.time() - parcial.stat().st_mtime < 1200:
        return   # já convertendo
    parcial.touch()
    log = open(CASA / "leve.log", "a")
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "leve", "--origem", str(origem), "--destino", str(destino)],
                     stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)


def cmd_leve(a):
    destino = Path(a.destino)
    parcial = destino.with_name(destino.stem + ".parcial.mp4")
    try:
        _video_leve(Path(a.origem), parcial)
        os.replace(parcial, destino)
    finally:
        parcial.unlink(missing_ok=True)
    return saida(ok=True, arquivo=str(destino))


def resumir(t, n=240):
    """Item do checklist no aviso: inteiro até n caracteres; acima disso, corta numa palavra com "…" (antes: [:90] cortava no meio,
    ex.: "não cortar palavras (")."""
    t = re.sub(r"\s+", " ", t or "").strip()
    if len(t) <= n:
        return t
    return t[:n].rsplit(" ", 1)[0].rstrip(" ,;:(") + "…"


def cmd_pendentes(a):
    PRAZO[0] = time.time() + PRAZO_PENDENTES
    vigia = threading.Timer(PRAZO_PENDENTES + 5, estourou)
    vigia.daemon = True
    vigia.start()
    est = ler(ESTADO, {})
    acoes, erros = PARCIAL["acoes"], PARCIAL["erros"]
    ETAPA[0] = "envios pelo link"
    if any(r.get("upload") and not r["upload"].get("recebido") for r in est.get("rascunhos", {}).values()):
        try:   # (1.85.0) vídeo que a pessoa subiu pelo link da Central
            ups = {u["codigo"]: u for u in rpc("cw_wa_uploads") or []}
        except central.ErroCentral as e:
            ups = {}
            erros.append("envios pelo link: {}".format(e))
        for numero, r in est.get("rascunhos", {}).items():
            up = r.get("upload")
            u = ups.get((up or {}).get("codigo"))
            if up and not up.get("recebido") and u and u.get("estado") in ("enviado", "usado"):
                up["recebido"] = u.get("arquivos") or []
                r["ultimo"] = time.time()
                n = len(up["recebido"])
                acoes.append({"place": r["place"], "chave": "link:" + up["codigo"],
                              "texto": "Recebi pelo link {} arquivo{}! 🎬{}".format(n, "s" if n != 1 else "",
                                       "" if r.get("briefing") else " Agora me diga como quer a edição (ou *padrão*).")})
    ETAPA[0] = "rascunhos parados"
    for numero, r in list(est.get("rascunhos", {}).items()):   # quem mandou e não disse "pronto": começa sozinho
        espera = a.espera if r.get("briefing") else max(a.espera, 900)   # sem briefing respondido, espera 15 min antes de ir no padrão
        if r.get("upload") and not r["upload"].get("recebido"):
            continue   # ainda esperando o vídeo do link
        if r.get("pode") or time.time() - float(r.get("ultimo") or 0) >= espera:
            if resta() < 25:
                continue   # pouco tempo nesta volta: copiar para o Drive pode demorar, fica para a próxima
            ETAPA[0] = "enviar o rascunho de {} para o Drive".format(numero)
            try:
                _enviar(est, numero)
                gravar(ESTADO, est)   # já enviado: não reenvia se a volta for cortada depois
                acoes.append({"place": r["place"], "chave": "inicio:" + r["dir"], "texto": texto_inicio(info())})
            except EsperandoLink:
                pass   # o Drive deste Mac ainda não trouxe a pasta: tenta na próxima volta
            except Exception as e:
                erros.append("rascunho de {}: {}".format(numero, e))
    gravar(ESTADO, est)
    ETAPA[0] = "status dos reels na central"
    try:
        status = rpc("cw_wa_status") or []
    except central.ErroCentral as e:
        return saida(ok=False, erro=str(e), acoes=acoes)
    avisados = est.get("avisados", {})
    raiz = None
    for p in status:
        local = est.get("pedidos", {}).get(p["pasta"]) or {}
        place = local.get("place") or "{}@s.whatsapp.net".format(p["numero"])
        ep = p.get("episodio") or {}
        if ep.get("estado") == "erro":
            ch = "erro-ep:{}".format(ep.get("id"))
            if ch not in avisados:
                acoes.append({"place": place, "chave": ch, "texto": "Não consegui preparar o seu vídeo: {}. A gestão já vê isso na Central.".format(
                    (ep.get("erro") or "erro sem detalhe")[:200])})
        for c in p.get("cortes") or []:
            if c["estado"] == "previa" and c.get("final_drive"):
                ch = "previa:{}:{}".format(c["id"], c.get("atualizado"))
                if ch in avisados:
                    continue
                if resta() < 8:
                    continue   # sem tempo nesta volta: avisa na próxima
                ETAPA[0] = "prévia do reel {} no Drive".format(c["id"])
                try:
                    raiz = raiz or raiz_drive()
                    final = raiz / c["final_drive"]
                    web = final.with_name(final.stem + "_web.mp4")   # (1.81.0) prévia leve que o servidor já fez: pequena, chega rápido
                    Path(a.saida).mkdir(parents=True, exist_ok=True)
                    if web.is_file() and web.stat().st_size <= MAX_WA:
                        leve = Path(a.saida) / "previa-{}.mp4".format(c["id"])
                        shutil.copyfile(web, leve)
                    elif final.is_file():   # (1.87.2) sem a prévia leve do servidor: converte em segundo plano e avisa na próxima volta
                        leve = Path(a.saida) / "previa-{}-{}.mp4".format(c["id"], re.sub(r"\D", "", str(c.get("atualizado")))[-14:])
                        if not leve.is_file():
                            _leve_em_segundo_plano(final, leve)
                            continue
                    else:
                        continue   # o Drive deste Mac ainda não baixou: tenta na próxima volta
                except Exception as e:
                    erros.append("prévia do reel {}: {}".format(c["id"], e))
                    continue
                ajuste = " (com o ajuste que você pediu)" if c.get("ajuste") else ""
                teste = "\nÉ um teste de uma versão nova do estilo de edição." if c.get("teste") else ""
                leg = (c.get("legenda_post") or "").strip()
                leg = "\n📝 Legenda sugerida para o post:\n{}\n".format(leg[:600]) if leg else ""
                ck = c.get("checklist") or []
                ic = {"feito": "✅", "nao_feito": "❌", "sem_medida": "❓"}
                lista = ("\n" + "\n".join("{} {}".format(ic.get(x.get("status"), "❓"), resumir(x.get("item"))) for x in ck[:10])
                         + ("\n❓ = confira você no vídeo" if any(x.get("status") == "sem_medida" for x in ck) else "") + "\n") if ck else "\n"
                acoes.append({"place": place, "chave": ch, "arquivo": str(leve), "corte": c["id"],
                              "texto": "Seu reel ficou pronto{}! 🎬{}Responda *aprovado* para mandar para a Publicação, ou diga o que mudar "
                                       "(pode ser texto ou áudio, com o momento, ex.: \"no 0:12 tira a pílula\").{}{}".format(ajuste, lista, teste, leg)})
            elif c["estado"] in ("erro", "reprovado") and c.get("erro") and not str(c.get("erro")).startswith("↻"):
                ch = "erro:{}:{}".format(c["id"], c.get("atualizado"))
                if ch not in avisados:
                    acoes.append({"place": place, "chave": ch, "texto": "O FabI.Ano não conseguiu terminar o seu reel: {}. A gestão já vê isso na Central.".format(
                        str(c["erro"])[:200])})
    return saida(ok=True, acoes=acoes, erros=erros)


def cmd_avisado(a):
    est = ler(ESTADO, {})
    av = est.setdefault("avisados", {})
    for ch in a.chave:
        av[ch] = time.time()
    est["avisados"] = {k: v for k, v in av.items() if time.time() - v < 60 * 86400}   # 60 dias
    gravar(ESTADO, est)
    return saida(ok=True)


def _meus(numero):
    return [p for p in rpc("cw_wa_status") or [] if p["numero"] == numero]


def cmd_decidir(a):
    numero, _c = resolver(a.place, a.numero)
    if not a.aprovar and not (a.ajuste or "").strip():
        return saida(ok=False, erro="diga --aprovar ou --ajuste")
    corte = a.corte
    if not corte:
        esperando = [c for p in _meus(numero) for c in p.get("cortes") or [] if c["estado"] == "previa"]
        if not esperando:
            return saida(ok=False, erro="nenhum reel esperando", texto="Não tenho nenhum reel seu esperando aprovação agora.")
        if len(esperando) > 1:
            return saida(ok=False, erro="mais de um", opcoes=[c["id"] for c in esperando],
                         texto="Você tem {} reels esperando aprovação. Responda citando a prévia (responder a mensagem dela) para eu saber qual.".format(len(esperando)))
        corte = esperando[0]["id"]
    try:
        rpc("cw_wa_decidir", p_corte=int(corte), p_numero=numero, p_aprovar=bool(a.aprovar), p_nota=None if a.aprovar else a.ajuste.strip())
    except central.ErroCentral as e:
        return saida(ok=False, erro=str(e), texto="Não deu: {}.".format(e))
    return saida(ok=True, corte=int(corte), texto="Aprovado! ✅ Vai para a Publicação." if a.aprovar else
                 "Anotado! O FabI.Ano vai refazer só isso e eu te mando a nova prévia aqui.")


def etapa_legivel(etapa):
    """A etapa da esteira às vezes é o comando que o Claude está rodando (caminhos do servidor): no WhatsApp só vai texto de gente."""
    e = (etapa or "").strip()
    return bool(e) and len(e) <= 80 and not re.search(r"[/;=$\\{}]|\b(cd|python3?|ffmpeg|bash|sh)\b", e)


def cmd_estado(a):
    numero, _c = resolver(a.place, a.numero)
    est = ler(ESTADO, {})
    linhas = []
    if numero in est.get("rascunhos", {}):
        r_ = est["rascunhos"][numero]
        if r_.get("upload") and not r_["upload"].get("recebido"):
            linhas.append("Estou esperando o vídeo pelo link que te mandei: {}#enviar/{}".format(CENTRAL_URL, r_["upload"]["codigo"]))
        else:
            linhas.append("Tenho {} arquivo(s) seu(s) esperando você dizer *pronto*.".format(len(r_["arquivos"]) + len((r_.get("upload") or {}).get("recebido") or [])))
    NOMES = {"na_fila": "na fila", "produzindo": "editando", "previa": "pronto, esperando sua aprovação (a prévia está aqui na conversa)",
             "aprovado": "aprovado, indo para a Publicação", "entregue": "entregue na Publicação", "erro": "com erro (a gestão já vê na Central)",
             "reprovado": "não saiu (a gestão já vê na Central)", "pausado": "pausado pela gestão"}
    EP = {"chegou": "chegou no servidor, vai começar", "preparando": "chegou no servidor, preparando o vídeo", "erro": "com erro ao preparar (a gestão já vê na Central)"}
    inf = info()
    meus = _meus(numero)
    ativos = [p for p in meus if any(c["estado"] in ("na_fila", "produzindo", "previa") for c in p.get("cortes") or [])
             or (not p.get("cortes") and time.time() - (_ts(p.get("criado")) or 0) < 86400)]
    for p in (ativos or meus)[-5:]:
        nome = re.sub(r"^WA \d{4}-\d{2}-\d{2} (\d{2})h(\d{2}) ", r"enviado às \1h\2 · ", p["pasta"].rsplit("/", 1)[-1])
        partes = []
        for c in p.get("cortes") or []:
            t = NOMES.get(c["estado"], c["estado"])
            if c["estado"] == "produzindo":
                ini = _ts(c.get("iniciado"))
                t += (" ({})".format(c["etapa"]) if etapa_legivel(c.get("etapa")) else "") + (" há {} min".format(int((time.time() - ini) // 60)) if ini else "")
            if c["estado"] == "na_fila" and c["id"] in (inf.get("fila") or []):
                t += " ({}º)".format((inf.get("fila") or []).index(c["id"]) + 1)
            prev = previsao(inf, c)
            if prev:
                t += " · previsão: por volta das " + hora(prev)
            partes.append(("ajuste: " if c.get("ajuste") and c["estado"] in ("na_fila", "produzindo") else "") + t)
        if not partes:
            ep = p.get("episodio") or {}
            partes.append(EP.get(ep.get("estado"), "a caminho do servidor") if ep else "a caminho do servidor")
        linhas.append("• {}: {}".format(nome, "; ".join(partes)))
    if inf and not inf.get("ligado") and any(c["estado"] in ("na_fila", "produzindo") for p in meus for c in p.get("cortes") or []):
        linhas.append(DESLIGADO)
    return saida(ok=True, texto="\n".join(linhas) or "Não achei nenhum reel seu nos últimos 30 dias.")


def cmd_ouvir(a):
    import base64
    import tempfile
    import ferramentas_mcp
    with tempfile.TemporaryDirectory() as td:
        mp3 = Path(td) / "audio.mp3"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(a.arquivo), "-t", "300", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(mp3)],
                       check=True, timeout=120)
        r = ferramentas_mcp.chamar({"acao": "transcrever", "ferramenta": "groq", "modelo": "whisper-large-v3", "nome": mp3.name, "idioma": "pt",
                                    "audio_b64": base64.b64encode(mp3.read_bytes()).decode(), "trabalho": "whatsapp"}, timeout=180)
    if r.get("erro"):
        return saida(ok=False, erro=str(r["erro"]), texto="Não consegui ouvir o áudio. Pode escrever o que mudar?")
    texto = " ".join((sg.get("texto") or "").strip() for sg in r.get("segmentos") or []).strip() or " ".join(
        (w.get("p") or "").strip() for w in r.get("palavras") or []).strip()
    return saida(ok=bool(texto), transcricao=texto, **({} if texto else {"texto": "O áudio veio sem fala. Pode escrever o que mudar?"}))


def main():
    ap = argparse.ArgumentParser(description="Reels pelo WhatsApp (agente FabI.Ano WhatsApp)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("entrar")
    for nome in ("receber", "enviar", "decidir", "estado", "briefing", "link"):
        p = sub.add_parser(nome)
        p.add_argument("--place", required=True)
        p.add_argument("--numero")
        if nome == "receber":
            p.add_argument("--arquivo", action="append", required=True)
        if nome in ("receber", "link"):
            p.add_argument("--titulo")
        if nome == "briefing":
            p.add_argument("--texto", required=True)
        if nome == "decidir":
            p.add_argument("--aprovar", action="store_true")
            p.add_argument("--ajuste")
            p.add_argument("--corte", type=int)
    p = sub.add_parser("pendentes")
    p.add_argument("--saida", required=True)
    p.add_argument("--espera", type=int, default=300)
    p = sub.add_parser("ouvir")
    p.add_argument("--arquivo", required=True)
    p = sub.add_parser("subir")
    p.add_argument("--dir", required=True)
    p = sub.add_parser("leve")   # interno: prévia leve em segundo plano
    p.add_argument("--origem", required=True)
    p.add_argument("--destino", required=True)
    p = sub.add_parser("avisado")
    p.add_argument("--chave", action="append", required=True)
    a = ap.parse_args()
    try:
        return {"entrar": cmd_entrar, "receber": cmd_receber, "enviar": cmd_enviar, "pendentes": cmd_pendentes, "avisado": cmd_avisado,
                "decidir": cmd_decidir, "estado": cmd_estado, "ouvir": cmd_ouvir, "briefing": cmd_briefing, "subir": cmd_subir, "link": cmd_link, "leve": cmd_leve}[a.cmd](a)
    except (central.ErroCentral, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
        return saida(ok=False, erro=str(e))


if __name__ == "__main__":
    sys.exit(main())
