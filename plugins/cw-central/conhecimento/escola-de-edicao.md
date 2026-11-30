# Escola de edição do CW Studios

Guia de decisão para os editores da esteira (começa pelo FabI.Ano, nos reels). Vale por cima de gosto pessoal; perde só para o
pedido de quem mandou o vídeo e para a receita do estilo. Cada técnica diz QUANDO usar, QUANDO NÃO usar e COMO pedir ao motor
(`edicao.json`, ver a receita do estilo). Tempos sempre da `linha_do_tempo.txt`, menos a velocidade, que usa o tempo do bruto.

## 1. O que faz um vídeo curto prender
- **Gancho em até 3 s.** O primeiro quadro já tem rosto ou ação e a frase mais forte (pergunta à dor, número, promessa). Nada de
  "oi, tudo bem", logo, respiração ou tela preta no começo. Se o melhor gancho está no meio da fala, ele vem para a frente só se
  o pedido ou a receita deixarem; senão, use título e punch-in no primeiro segundo.
- **Algo novo a cada 3–5 s.** Troca de plano, punch-in, pílula, tela do sistema, b-roll, transição ou mudança de velocidade.
  Rosto parado no mesmo enquadramento por mais de 6 s é vídeo "morto".
- **Ritmo acompanha a fala.** Fala rápida e animada: cortes secos e curtos. Momento sério ou de emoção: deixe respirar (pausa
  curta, sem música por um instante).
- **Um único fio.** Cada trecho empurra para o próximo: problema → virada → prova → resultado → chamada. O que não serve ao fio
  sai; o que é fala única com conteúdo, fica (nunca corte conteúdo para "caber").
- **Final que fecha.** Chamada clara (comente, siga, peça a demo) e o encerramento da marca. Nunca terminar no meio da frase.

## 2. Cortes
| Técnica | Quando | Quando não |
|---|---|---|
| Corte seco (jump cut) | tirar pausa, erro, repetição dentro da fala; dá ritmo | quando o salto de enquadramento fica feio: compense com punch-in leve |
| J-cut / L-cut (som antes ou depois da imagem) | entrada em cena nova, reação, b-roll sobre a fala | fala muito rápida (fica confuso) |
| Corte na ação | pessoa levanta, anda, abre a porta: corte no meio do gesto | sem gesto, não force |
| Match cut | dois planos com a mesma forma ou movimento (pedido no papel → pedido na tela) | se precisar explicar, não use |
| Corte no beat | troca de plano, transição, pílula caindo na batida da trilha (`"no_beat": true`) | a FALA nunca se ajusta ao beat; só os efeitos |

## 3. Velocidade (o que a esteira mais errava)
- **Acelere** deslocamento, preparação, espera, caminhada, montagem, tarefa repetitiva: tudo que mostra "o caminho" sem fala
  importante. Fator 2–4x. Em vez de cortar uma ação longa que conta a história (ex.: andar 20 m até a mesa para tirar o pedido),
  ACELERE: o público vê o esforço sem perder tempo. `{"bruto_de": 40.2, "bruto_ate": 48.0, "fator": 3}`.
- **Fala não acelera mais que 1,25x** (a voz distorce). O motor já faz isso sozinho: dentro do trecho, o silêncio vai no fator
  pedido e a fala fica em 1,25x. Se o trecho é quase todo fala, prefira cortar a pausa a acelerar.
- **Desacelere (0,5–0,7x)** reação forte, revelação, o momento do "uau", um gesto que precisa ser visto. Curto: 0,5–1,5 s.
  Nunca durante fala.
- **Congelar quadro** (`congelar`, 0,5–1,2 s) para marcar um ponto: o rosto na hora da frase de impacto, o número na tela.
- **Rampa**: saindo de uma aceleração, entre com punch-in ou whoosh para o corte não parecer erro.

## 4. Câmera e movimento
- **Punch-in** (`zoom` modo `punch`, 1,08–1,15) na palavra de impacto (número, promessa, "olha isso", CTA). No máximo um a cada
  4–6 s, senão vira tique.
- **Aproximação lenta** (`modo` `lento`, 1,03–1,06) em fala longa e séria, para o plano não ficar parado.
- **Menos zoom** quando o pedido disser, quando há duas pessoas no quadro, ou quando o enquadramento corta testa ou queixo:
  `zoom_max` 1,0–1,1.
- Nada de zoom em tela do sistema dividida nem em b-roll.

## 5. Transições
- **Corte seco** é o padrão. Transição é tempero: só na troca de BLOCO (problema → solução, rosto → tela, fora → dentro).
- **Flash da marca** (`flash`) em virada de tom ou revelação; **whip** (`whip`) em mudança de lugar ou de tempo; **blur** na
  saída de uma aceleração. Sempre com whoosh (o motor põe sozinho). No máximo uma a cada ~8 s.

## 6. Música e som
- **Toda peça tem trilha**, salvo pedido contrário, no nível `baixo` (−30 LUFS) ou `medio` (−24) com **ducking** (a trilha
  abaixa sozinha quando alguém fala). Vídeo de campo com muito ruído: `baixo`. Vídeo animado/sem fala por trechos: `medio`.
- **Entrada**: a trilha pode entrar depois do gancho (`entra` = fim do gancho) para a primeira frase soar limpa.
- **Silêncio dramático** (`pausas`): 0,5–1,5 s sem trilha logo antes da revelação ou da frase principal. Uma vez por vídeo.
- **Clima**: escolha a trilha pelo clima do vídeo (animado, inspirador, tenso, divertido). Só trilhas da biblioteca da marca ou do
  estilo (licença). Se a biblioteca não tiver o clima pedido, use a padrão e diga no `motivo`.
- **SFX** discretos: whoosh nas transições, pop em pílula. Nunca mais alto que a voz.

## 7. Texto na tela
- **Legenda sempre** (a maioria assiste sem som), verbatim, curta (1–4 palavras por vez), palavra-chave destacada, fora do rosto e
  da área que o Instagram cobre.
- **Título/gancho** no topo nos primeiros segundos; **pílulas** resumem o que é dito (entram na palavra, saem em seguida).
- **Números** contam até o valor; **nomes de marca** sempre certos (Cardápio Web).

## 8. Formatos de corte
| Formato | Estrutura | Marca registrada |
|---|---|---|
| Fala para a câmera (talking head) | gancho → problema → virada → prova → CTA | jump cuts, punch-in nas frases fortes, pílulas |
| Vlog / bastidor / visita | chegada → apresentação → ação → reação → fechamento | velocidade nas caminhadas, J-cuts, trilha mais presente |
| Tutorial com tela | dor → "olha como faz" → passos na tela → resultado | tela dividida, anel no clique, cortes secos entre passos |
| Antes e depois | como era (lento, travado) → virada → como ficou (rápido) | contraste de ritmo: "antes" mais lento/sem trilha, "depois" acelerado e com trilha |
| Storytelling | situação → conflito → virada → lição | ritmo que cresce, silêncio antes da virada, câmera lenta na reação |
| Trecho de podcast | pergunta forte → resposta com payoff | rosto de quem fala, legenda forte, pouco efeito |
| Lista ("3 erros que…") | promessa → item 1, 2, 3 → CTA | número na tela a cada item, transição curta entre itens |

O formato vem do pedido; sem pedido, escolha pelo material (tem caminhada e cenário? vlog/antes e depois; tem tela? tutorial) e
diga no `motivo` qual escolheu.

## 9. Antes de entregar (o olho do editor-chefe)
- O pedido inteiro, item por item: cada item foi feito? Como comprovar (tempo no vídeo, `edicao_aplicada.json`)? Item sem prova
  conta como NÃO feito: diga no `motivo`, nunca diga que fez.
- Assista em sequência (folha de quadros a cada 2 s): ritmo, rosto no centro, legenda legível, nada parado 6 s.
- Ouça pelos números: voz em ~−14 LUFS, trilha audível nos trechos sem fala, sem estouro.
