"""faster_whisper "de mentira" para os scripts dos estilos rodarem no servidor: transcreve no whisper-large-v3 da Groq
(pela função Ferramentas da central, a mesma do podcast) em vez do Whisper no processador, que é bem mais lento.
Mesma interface que os scripts usam: WhisperModel(...).transcribe(audio, language=..., word_timestamps=True) devolve
(segmentos com .start/.end/.text/.words[.word/.start/.end/.probability], info). Se a Groq falhar, usa o faster-whisper de verdade.
Fica ativo pelo PYTHONPATH que a esteira põe (não vale para "python -I")."""
import base64
import os
import subprocess
import sys
import tempfile
import time
import wave
from types import SimpleNamespace

_SHIM = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PEDACO = 600   # a Groq aceita até ~25 MB por pedido: 10 min em mp3 de 32 kbps cabe com folga


def _whisper_de_verdade():
    """O faster-whisper instalado. Importa com este pacote fora do caminho: o de verdade faz "from faster_whisper.audio import ...",
    que achava este aqui (sem .audio) e quebrava justo quando a Groq falhava."""
    import importlib
    este, antes = sys.modules.pop("faster_whisper", None), sys.path[:]
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != _SHIM]
    try:
        return importlib.import_module("faster_whisper")
    except ImportError:
        raise ImportError("faster-whisper não está instalado")
    finally:
        sys.path[:] = antes
        if este is not None:   # quem importou este pacote continua com ele; o de verdade fica guardado no modelo local
            sys.modules["faster_whisper"] = este


def _para_wav(audio, destino):
    if isinstance(audio, (str, os.PathLike)):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(audio), "-ac", "1", "-ar", "16000", destino], check=True)
        return
    import numpy as np
    x = np.clip(np.asarray(audio, dtype="float32"), -1, 1)
    with wave.open(destino, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((x * 32767).astype("<i2").tobytes())


def _trecho(clip):
    """clip_timestamps do faster-whisper ([ini, fim, ...] ou "ini,fim"): devolve (ini, fim ou None) para cortar o áudio."""
    if isinstance(clip, str):
        clip = [float(x) for x in clip.split(",") if x.strip()]
    if not clip:
        return 0.0, None
    clip = [float(x) for x in clip]
    return clip[0], (clip[-1] if len(clip) > 1 else None)


def _groq(audio, language, clip=None):
    pasta = os.environ.get("CW_SCRIPTS") or ""
    if pasta and pasta not in sys.path:
        sys.path.insert(0, pasta)
    import ferramentas_mcp
    import shutil
    tmp = tempfile.mkdtemp(prefix="groq-")
    try:
        return _groq_em(audio, language, clip, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _groq_em(audio, language, clip, tmp):
    wav = os.path.join(tmp, "a.wav")
    _para_wav(audio, wav)
    with wave.open(wav) as w:
        dur = w.getnframes() / float(w.getframerate())
    c0, c1 = _trecho(clip)   # só o trecho pedido (ex.: o confere_reel tira a vinheta do fim); o tempo continua o do áudio inteiro
    fim = min(dur, c1) if c1 else dur
    segs = []
    for k in range(int(max(0.0, fim - c0) // _PEDACO) + 1):
        ini = c0 + k * _PEDACO
        if ini >= fim:
            break
        mp3 = os.path.join(tmp, "p{}.mp3".format(k))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(ini), "-t", str(min(_PEDACO, fim - ini)), "-i", wav, "-ac", "1", "-ar", "16000",
                        "-b:a", "32k", mp3], check=True)
        r = None
        for tentativa in range(5):
            try:
                r = ferramentas_mcp.chamar({"acao": "transcrever", "ferramenta": "groq", "modelo": "whisper-large-v3", "idioma": language or "pt",
                                            "nome": os.path.basename(mp3), "audio_b64": base64.b64encode(open(mp3, "rb").read()).decode(),
                                            "trabalho": "estilo"}, timeout=300)
                if r.get("erro"):
                    raise RuntimeError(r["erro"])
                break
            except Exception:
                if tentativa == 4:
                    raise
                time.sleep(4 * (tentativa + 1))   # limite de pedidos por minuto: espera e tenta de novo
        palavras = [SimpleNamespace(word=" " + (w.get("p") or "").strip(), start=round(w["i"] + ini, 3), end=round(w["f"] + ini, 3), probability=1.0)
                    for w in r.get("palavras") or []]
        for sg in r.get("segmentos") or []:
            a, b = sg["inicio"] + ini, sg["fim"] + ini
            segs.append(SimpleNamespace(start=a, end=b, text=" " + (sg.get("texto") or "").strip(),
                                        words=[w for w in palavras if a - 0.05 <= w.start < b + 0.05]))
        if not r.get("segmentos") and palavras:
            segs.append(SimpleNamespace(start=palavras[0].start, end=palavras[-1].end, text=" ".join(w.word.strip() for w in palavras), words=palavras))
    return segs, SimpleNamespace(language=language or "pt", duration=dur)


class WhisperModel:
    def __init__(self, *a, **k):
        self._a, self._k, self._local = a, k, None

    def transcribe(self, audio, language=None, word_timestamps=False, **k):
        try:
            segs, info = _groq(audio, language, k.get("clip_timestamps"))
            return iter(segs), info
        except Exception as e:
            print("transcrição na Groq falhou ({}); usando o Whisper do servidor".format(e), file=sys.stderr)
            if self._local is None:
                self._local = _whisper_de_verdade().WhisperModel(*self._a, **self._k)
            return self._local.transcribe(audio, language=language, word_timestamps=word_timestamps, **k)
