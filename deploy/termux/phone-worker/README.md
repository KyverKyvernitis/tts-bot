# Phone Worker Termux

## Conexão SSH direta com a VPS

O modo `PHONE_WORKER_TRANSPORT=ssh` usa dois clientes OpenSSH persistentes,
supervisionados pelo watchdog atual. TTS/Teto e comandos curtos usam um canal;
cache, arquivos e streams de música usam outro. O telefone inicia as conexões
com o IP público da VPS, e os endpoints HTTP ficam em loopback. Heartbeat,
atualizações e recuperação funcionam sem dependência operacional de Tailscale.

O [guia SSH da Osaka](../../oci/SSH-PHONE.md) contém os comandos de preparação,
cadastro da chave pública, ativação, diagnóstico e benchmark. Atualize os fontes
do telefone antes de executar `prepare --bundle`. Para um worker já pareado,
conserve o ID e os tokens atuais; não refaça o pareamento apenas para mudar o
transporte. A chave privada do telefone permanece no Termux.

A ativação é uma operação de migração em janela sem reprodução. Depois dela,
uma queda do SSH refaz somente os canais, mantendo o worker e o Music Agent.
O bootstrap e os launchers canônicos preservam o caminho de recuperação ao
trocar `current` ou voltar a uma base compatível com SSH. Configuração e chaves
ficam fora das releases. Uma porta local aberta não é prova de saúde: o painel
mostra a confirmação HTTP real e a idade da amostra.

O primeiro áudio continua sendo transmitido em blocos pelo protocolo existente.
O Edge consulta a Microsoft pela Internet do telefone, conservando essa origem
independente da VPS. A velocidade deve ser medida no aparelho; SSH não implica
ganho automático sobre uma conexão WireGuard direta.

## TTV: voz, idioma, tom e velocidade por usuário

O worker `1.11.41` aceita `ttv_voice_id`, `ttv_language`, `ttv_pitch_semitones` e
`ttv_speech_rate` por requisição. As personagens são `kasane-teto` e, quando
instalada, `hatsune-miku`. A escolha da personagem não altera o perfil global da voicebank instalada. Tom e
velocidade pessoais funcionam tanto com UTAU/ESPER quanto com WORLDLINE-R,
sem escrever no `.env` nem alterar os controles dos outros usuários.

O painel `_tts` chama esse modo de **TTV (TextToVocaloid)**. O formulário
oferece seleção de voz, idioma e dois grupos de cinco opções, como o Edge, sem textos
explicativos adicionais. Velocidades: 50%, 75%, 100%, 125% e 150%. Tons:
-4, -2, 0, +2 e +4 semitons. Valores personalizados já salvos são preservados;
fora dos presets, o valor atual aparece no título e o grupo fica opcional.
O botão **Ouvir amostra** envia um MP3 privado; **Restaurar padrões** volta
ao tom original e à velocidade normal, conservando voz e idioma. O bloco TTV é ocultado com o telefone
offline, enquanto a amostra exige o renderer pronto.

**Português adaptado** (`pt-BR`) é o idioma de leitura padrão, inclusive em
pedidos antigos. **Inglês** (`en-US`) usa o CMUdict offline embutido, acentos
ingleses e a bank English-CVVC em `~/voicebanks/kasane-teto-english` ou
`PHONE_WORKER_TETO_ENGLISH_VOICEBANK_DIR`. A seleção muda a pronúncia, sem
traduzir o texto. Sem a bank English, o pedido em inglês falha explicitamente.

Pedidos antigos continuam aceitando `teto_pitch_semitones` e a velocidade
global. Os pedidos novos usam controles pessoais e caches separados. Uma
personagem desconhecida é recusada antes da síntese; ela não vira outra voz.
O status anuncia `ttv_personal_settings`, `ttv_voices`, `ttv_languages` e
`ttv_language_fingerprints`, e a resposta raw
confirma os controles pelos cabeçalhos `X-Core-Worker-TTV-*`.

A versão `1.11.36` corrige a resposta raw com tom **Normal**: o valor numérico
zero agora chega ao bot como `0.0`, em vez de um cabeçalho vazio. Isso permite
validar o áudio das mensagens e do botão **Ouvir amostra** nos dois idiomas,
inclusive quando o áudio já está no cache.

Ao aplicar o patch pelo updater do Discord, a automação publica a release
completa do worker. O bootstrap do Termux consulta a atualização normalmente
a cada cinco minutos e reinicia o worker após promover a release. Confira a
versão `1.11.41` no status antes de testar mensagens e amostras. Os arquivos locais
da voicebank, ESPER e a configuração do aparelho continuam em seus caminhos.

## Hatsune Miku English CVVC

O [kit da Miku](../../miku-utau/README.md) instala o ZIP English CVVC do autor
DEMO em `~/voicebanks/hatsune-miku-english`. Ele configura as variáveis
`PHONE_WORKER_MIKU_*` e usa o ESPER instalado, sem selecionar a personagem nos
ajustes pessoais nem alterar as variáveis da Teto. O ZIP é um port de terceiros;
não é um produto UTAU oficial da Crypton.

A Miku possui renderer, status e caches próprios. O worker anuncia os idiomas
e fingerprints por personagem em `ttv_voices`. O sufixo `_D4` e as vogais do
inventário inglês são resolvidos somente para esse banco. **Português adaptado**
usa aproximações desses sons; **Inglês** usa o G2P inglês. Nenhum modo traduz o
texto. Se a Miku estiver ausente ou indisponível, o pedido falha explicitamente.

Após a instalação, reinicie o worker com o script canônico e escolha **Hatsune
Miku** no formulário TTV. O kit gera WAVs, MP3s e um relatório para testar os dois
idiomas no aparelho antes de avaliar a pronúncia por audição.

Em `1.11.38`, a Miku admite até quatro grupos de fragmentos simultâneos, com
notas do mesmo WAV em sequência. `PHONE_WORKER_MIKU_RENDER_THREADS` permite
selecionar de 1 a 4 tarefas; o limite da Teto permanece em 2. A mudança preserva
o PCM e as identidades dos caches. O kit v5 de validação compartilha
`~/phone-worker/cache/miku-fragments` com o worker e respeita
`PHONE_WORKER_MIKU_FRAGMENT_CACHE_DIR`. As amostras podem ser reutilizadas
sem nova síntese quando os parâmetros coincidem.

Os logs de síntese passam a informar `workers`, `fragment_hits`,
`fragment_misses` e `resampler_calls`. O benchmark do kit mede 2 versus 4
tarefas com análise aquecida e caches temporários; o resultado no aparelho
determina o ganho, sem inferi-lo dos testes Linux x64.

## Pronúncia e junções da Miku e da Teto

Em `1.11.39`, o renderer UTAU `speech-4g-cvvc-pauses` aproveita transições VC
gravadas que antes eram ignoradas entre sílabas com CV simples. Ele conserva
os ataques completos e as caudas já representadas, sem acrescentar aliases
ausentes. O planejamento também corrige o acento dos nomes e exceções lexicais.
As pausas internas recebem suavização de quatro milissegundos nas bordas de
áudio expostas, sem alongar a frase nem alterar as junções contínuas.

Tom, velocidade, flags, banks e número de tarefas são preservados. O cache de
frases identifica a nova revisão; os fragmentos com parâmetros iguais e a
análise do ESPER continuam reutilizáveis. A primeira frase nova pode precisar
de mais transições, mas mantém a execução paralela da revisão anterior.

O [kit de qualidade](../../ttv-quality/README.md) compara MP3s do código anterior
e do atual usando a mesma configuração, sem mudar a voz do bot. As
[referências e limites](../../ttv-quality/RESEARCH.md) explicam o que foi
aproveitado das orientações da comunidade brasileira. A avaliação de clareza
e naturalidade continua dependendo da audição.

## Teto UTAU e WORLDLINE-R

O worker `1.11.39` usa a Teto UTAU local, com os backends `utau` e `worldline-r`. A integração VOICEPEAK foi retirada:
configurações antigas que selecionavam esse backend passam a usar UTAU e as
variáveis `PHONE_WORKER_VOICEPEAK_*` não são utilizadas. A atualização preserva
o `.env` do aparelho. Para WORLDLINE-R, use a configuração indicada abaixo.
Uma solicitação explícita da Teto não troca para outra voz quando a síntese falha.

O backend **WORLDLINE-R** sintetiza a frase inteira com uma curva de altura
compartilhada, usando a API nativa do OpenUtau 0.1.565. Ele roda pelo Python do
Ubuntu ARM64 existente no Termux, sem Box64 nem interface gráfica. Não coloque
`libworldline.so` em `PHONE_WORKER_TETO_RESAMPLER_COMMAND`: configure
`PHONE_WORKER_WORLDLINE_CONTAINER=voicepeak-arm64` e
`PHONE_WORKER_WORLDLINE_LIBRARY=/data/data/com.termux/files/home/.worldline-r/lib/libworldline.so`.
O nome do container é histórico e não inicia VOICEPEAK.

O padrão continua `utau`. Teste o WAV com a sua voicebank antes de selecionar
`PHONE_WORKER_TETO_BACKEND=worldline-r` no `.env`. Consulte o
[teste e os comandos](../../worldline-r/README.md). O status WORLDLINE-R anuncia
`renderer_version=worldline-r-phrase-2`. Essa versão corrige os fades de pares
isolados de sílabas sobrepostas. O [kit de comparação](../../worldline-r/README.md#comparar-o-timbre-e-as-junções)
gera WAVs com os envelopes anteriores, os corrigidos e a bank English oficial
opcional, sem alterar o `.env`. A pronúncia PT-BR usa aproximações dos
sons disponíveis na voicebank; geração válida de WAV não comprova naturalidade.

O [kit ESPER-Utau](../../esper-utau/README.md) usa o backend UTAU existente para
comparar esse resampler Linux ARM64 com WORLDLINE-R no Termux. Instala o runtime
em pasta separada, mantém os arquivos de análise fora da voicebank e gera WAV
ou MP3. Os comparadores preservam o `.env`; o comando separado
`activate-esper.py` valida a síntese e seleciona ESPER como resampler da Teto,
com backup da configuração, English/C4/rate1.0/flagsB0 e prazos de 120 s.
O comparador `compare-breathiness.py` testa níveis de soprosidade positivos e
negativos, com volume nivelado somente nos MP3s de comparação.

## Reinício após atualização de fontes

O supervisor compara o hash do processo confirmado com o manifesto da release
promovida. Uma alteração de fontes passa a reiniciar o worker mesmo quando o
número de versão não muda. O bootstrap usa o mesmo arquivo de PID padrão do
supervisor e solicita `--force-restart` após promoção ou rollback. Isso evita
manter um daemon com módulos antigos depois de atualizar `current`.

Para conferir a Teto UTAU depois de receber a release, consulte `/tts-agent/status`:
esse renderer anuncia `renderer_version=speech-4g-cvvc-pauses` e
`phonemizer_version=ptbr-g2p-xsampa-cvvc-v3`. Se o serviço ainda mostra o
estado antigo, o reinício manual canônico é
`bash ~/.core-worker-runtime/current/start-phone-worker.sh --force-restart`.
Não desative o guard de recursos: builds e atualizações em andamento continuam
bloqueando a síntese pesada até sua conclusão.

## Teto English CVVC para PT-BR: renderer `speech-4f-articulation`

A revisão 4F mantém a voicebank English 150401 e o renderer de fala por frase
da 4E, com correções de articulação e planejamento fonético. A síntese UTAU usa
o resampler configurado, incluindo Straycat/WORLD ou ESPER. O G2P PT-BR permanece separado da voicebank, com fonemas
planejados contra o inventário X-SAMPA/CVVC da Teto English. A bank japonesa
permanece disponível como fallback de compatibilidade.

Seleção padrão (`PHONE_WORKER_TETO_VOICEBANK_MODE=auto`):

1. tenta `$HOME/voicebanks/kasane-teto-english` como `english-cvvc`;
2. valida o `oto.ini` e exige por padrão pelo menos 500 aliases;
3. se a English estiver ausente/inválida, volta para
   `PHONE_WORKER_TETO_VOICEBANK_DIR` sem derrubar a engine.

É possível fixar `english` ou `standard` com
`PHONE_WORKER_TETO_VOICEBANK_MODE`. O caminho da English pode ser substituído
por `PHONE_WORKER_TETO_ENGLISH_VOICEBANK_DIR`. Nenhuma voicebank é distribuída
no updater.
O status informa `voicebank_mode`, `voicebank_fallback` e
`voicebank_fallback_reason`; em `auto`, o motivo da troca para o banco japonês
fica visível mesmo quando a engine continua pronta.

O pipeline principal fica:

`texto PT-BR -> G2P -> X-SAMPA -> planner CVVC/CC -> oto.ini -> resampler selecionado -> WAV`

O deslocamento de tom pode ser enviado por requisição em
`teto_pitch_semitones`, limitado a `-4.0..+4.0` e quantizado em passos de `0.5`.
O bot usa `0.0` como padrão de TTV, igual ao WAV do validador; chamadas que não enviam o
campo preservam offset `0.0`. O valor participa da identidade de cache para não
reutilizar áudio sintetizado em outro tom.

O planner tenta primeiro aliases completos de início/VCV/CCV. Se eles não
existirem, usa transições VC e CC presentes no `oto.ini`. Encontros como `br`,
`tr`, `pr`, `gr`, `pl` deixam de exigir uma vogal japonesa artificial quando a
English possui o cluster. `S`, `Z`, `tS`, `dZ`, `v`, `j`, `w`, `N` e outros
fonemas da bank são usados diretamente. Quando o banco não oferece `J`/`L`
dedicados, os sons `nh` e `lh` recebem aproximações composicionais:
`nh -> n+j`, `lh -> l+j`. O `r/rr` forte é aproximado por `h`; o `r` fraco usa
os aliases contextuais de `r` e tenta `4`
quando a combinação existir.

Ditongos orais tentam aliases nativos como `aI`, `eI`, `OI`, `aU` e `oU`
somente quando eles existem no banco carregado; senão preservam vogal e glide.
Vogais e ditongos nasais procuram aliases dedicados, como `a~` e `a~w`. Sem
esses aliases, usam núcleo oral, cauda nasal curta com `N` e, nos ditongos, o
glide ao final. A revisão G2P v2 preserva esse glide em palavras como `bem`,
`também`, `bens` e `homens` e mantém a ordem vogal, nasal e glide.
A English oficial ainda depende dessas aproximações para sons PT-BR ausentes;
um alias existente não garante que a gravação reproduza a pronúncia portuguesa.

A resposta de síntese publica `voicebank_profile`, `cvvc_direct`,
`cvvc_transitions`, `cluster_hits`, `approximated_phonemes` e
`coverage_percent`. A resposta raw também inclui
`X-Core-Worker-Teto-Voicebank-Profile`, `X-Core-Worker-Teto-Coverage` e
`X-Core-Worker-Teto-Cluster-Hits`. Esses campos ajudam a localizar aliases
ausentes e aproximações, mas cobertura e telemetria não medem inteligibilidade
ou naturalidade. A validação da fala exige ouvir o WAV.

Os caches WORLD `*_wav.sc` não precisam existir na instalação inicial. Straycat
os cria sob demanda por WAV; o agrupamento por arquivo continua impedindo duas
análises concorrentes do mesmo sample.

Os aliases English CVVC deixam de ser concatenados como blocos independentes.
O compositor `phrase-continuous` usa `preutterance` para iniciar cada VCV/cluster
antes do boundary lexical, usa `overlap` como janela de crossfade e faz
transições/codas funcionarem como overlays. Somente núcleos vocálicos avançam
a maior parte do relógio da fala. O renderer também inclui o preutterance no
budget entregue ao Straycat, evitando que um VCV posicionado cedo termine cedo
e corte o começo/fim da sílaba.

A 4F reserva o tempo de articulação das transições e dos clusters a partir do
`preutterance` e da duração de cada fragmento. Isso protege o trecho consonantal
antes da entrada do próximo núcleo vocálico. Nasais, glides e codas sucessivos
também recebem tempo para chegar à sua região articulada; o núcleo anterior
mantém uma janela mínima de vogal. Pausas de pontuação passam a considerar o
fim dos samples e a entrada antecipada do próximo fragmento. Caudas que o
resampler arredonda além do tempo pedido são cortadas para não ocupar essas
pausas ou a articulação seguinte.

Quando o OTO traz uma entrada longa (por exemplo, 250 ms antes de `e N`),
o renderer remove o excesso de vogal no `offset` enviado ao resampler,
ajustando consonant, preutterance, overlap e cutoff junto. A posição original
da consoante no WAV fica preservada; limitar apenas o PCM cortaria a nasal.
A compensação considera a velocidade UTAU. Auxiliares sem alias não reservam
articulação silenciosa, mas continuam registrados em `missing_phonemes`.

A 4F amostra a mesma curva de pitch em coordenadas de tempo reais da frase,
incluindo o preutterance e a cauda de cada fragmento. Auxiliares e núcleos
sobrepostos recebem o mesmo alvo de F0 no mesmo instante, preservando tonicidade
e o deslocamento de tom. O timing dos núcleos considera
tonicidade, palavra funcional, onset/coda, ditongo e posição na palavra. O
planner de aliases deixa de aceitar simplesmente o primeiro hit e pontua aliases
renderizáveis por cobertura de contexto e saúde do OTO.

Antes de misturar um fragmento novo, o compositor mede a energia local e aplica
correção conservadora de RMS quando existe um salto grande entre gravações. A
janela OTO usa fade sin²/cos² com inclinação nula nas bordas. A telemetria publica
`alias_path_cost`, `mean_nucleus_ms`, `nucleus_duration_stddev_ms`,
`pitch_boundary_max_cents`, `continuity_repairs`, `energy_boundary_max_db`, além
dos campos `timeline_*` anteriores.
`pitch_alignment_mode=absolute-timeline` identifica o alinhamento da 4F.
`pitch_boundary_max_cents` continua sendo uma métrica do plano lexical anterior
ao alinhamento, identificada por `pitch_boundary_metric=lexical-plan-not-audio`;
ela não mede o pitch do WAV. O fingerprint de render e o schema de fragmentos
mudaram para separar os caches desta revisão.


Configuração recomendada:

```env
CORE_WORKER_PROFILE=turbo
PHONE_WORKER_TETO_ENABLED=true
PHONE_WORKER_TETO_VOICEBANK_MODE=auto
PHONE_WORKER_TETO_VOICEBANK_DIR=$HOME/voicebanks/kasane-teto
PHONE_WORKER_TETO_ENGLISH_VOICEBANK_DIR=$HOME/voicebanks/kasane-teto-english
PHONE_WORKER_TETO_RESAMPLER_COMMAND=$HOME/bin/straycat-rs
PHONE_WORKER_TETO_SPEECH_RATE=1.0
PHONE_WORKER_TETO_MODULATION=15
PHONE_WORKER_TETO_RENDER_THREADS=2
PHONE_WORKER_TETO_LENGTH_MODE=auto
```

Validação isolada da English CVVC (o `--mode` evita que o validador teste a bank errada quando as duas estão instaladas):

```bash
python ~/phone-worker/scripts/validate-teto-assets.py \
  --mode english \
  --voicebank "$HOME/voicebanks/kasane-teto-english" \
  --resampler "$HOME/bin/straycat-rs" \
  --render-test --text "Brasil trabalho problema" \
  --output "$HOME/teto-teste.wav"
```

O JSON informa o banco realmente selecionado em `status.root` e
`status.voicebank_profile`, além das versões do renderer e do phonemizer.
`--output` salva os mesmos bytes WAV retornados pelo renderer e requer
`--render-test`; a pasta de destino deve existir. Sem `--output`, o teste antigo
continua retornando apenas os metadados. Falhas de síntese ou escrita saem com
código `3`; assets indisponíveis saem com `2`.

### Auditoria por audição e comparação com OpenUTAU

Execute a auditoria isolada quando o worker e os builds estiverem ociosos. O
validador não participa do guard de recursos do daemon; os limites de tamanho,
texto e tempo do renderer continuam ativos. O guard do serviço permanece
inalterado. Fixe `--mode english` durante o diagnóstico para não confundir uma
volta automática ao banco japonês com o resultado da English.

```bash
python ~/phone-worker/scripts/validate-teto-assets.py \
  --mode english \
  --voicebank "$HOME/voicebanks/kasane-teto-english" \
  --resampler "$HOME/bin/straycat-rs" \
  --audit-dir "$HOME/teto-audit/atual"
```

A pasta recebe dez WAVs de frases PT-BR com encontros consonantais, nasais,
`nh`/`lh`, róticos, perguntas e exclamações. Cada WAV tem um JSON com o texto e
metadados; `summary.json` reúne as versões, banco selecionado e falhas. Cada
frase tem limite de 30 segundos de processamento e 8 MiB de áudio; as frases
são renderizadas em sequência. A auditoria só roda quando `--audit-dir` é
pedido. Uma nova tentativa remove o WAV antigo da frase antes de renderizá-la,
para não apresentar áudio anterior em caso de falha.

Para comparar revisões, gere uma pasta `antes` com a revisão anterior, se ela
estiver disponível, e outra `atual` com esta revisão. Use exatamente a mesma
voicebank, `oto.ini`, resampler, velocidade, tom base e dispositivo de saída.
O validador e o bot usam deslocamento de tom `0.0` por padrão. Se houver um tom
personalizado salvo, use `0.0` no painel para comparar as mesmas configurações.

Ouça cada WAV sem abrir o texto nem os JSONs e anote o que entendeu. Depois
confira a frase esperada e registre palavras erradas, consoantes ausentes,
nasais, pausas e naturalidade. Se outra pessoa puder embaralhar a ordem entre
`antes` e `atual`, o teste reduz a influência de saber qual revisão está tocando.
Cobertura alta ou transcrição automática correta são evidências auxiliares;
não substituem esse teste.

No OpenUTAU, carregue a mesma instalação da voicebank e o mesmo `oto.ini`,
selecione o mesmo resampler compatível e recrie algumas frases com os aliases
e os tempos de fala. Exporte WAV com tom e velocidade comparáveis. O banco
English não fornece pronúncia PT-BR automática; registre os aliases escolhidos,
pois o phonemizer do OpenUTAU pode produzir uma sequência diferente. Se a
articulação ficar clara no OpenUTAU e borrada no bot, revise o planejamento e
as sobreposições do bot. Se a mesma aproximação soar ruim nos dois, ela é uma
limitação dos samples/aliases e pode exigir outro banco ou outro motor.

## Painéis técnicos do bot

Desde a extração de outubro de 2026, use `_base` para anexar a Base Git leve e
`_status` para Servidores e TTS. `_status tts` abre o resumo TTS, com telas de
engines e de voz/conexão. O comando `/vps` foi removido; suas referências nas
notas históricas abaixo descrevem versões anteriores. Os comandos técnicos
continuam exclusivos do dono na guilda técnica configurada. A configuração de
presença agora usa `_presenca` (alias `_presence`).

## Limpeza e lifecycle 1.11.5

O supervisor reconhece processos `phone_worker.py` de releases históricos dentro de `.core-worker-runtime/releases/` como pertencentes ao Core Worker. Isso permite encerrar somente agents antigos confirmados antes de iniciar o `current`, evitando listeners órfãos em 8766/8768 sem usar `pkill` amplo.


## 1.11.0 — control plane recuperável e updater bootstrap independente

A versão `1.11.0` elimina a dependência estrutural entre o agent Termux e a porta HTTP local. Heartbeat, polling de jobs, envio de resultados e pull de atualização iniciam antes do `ThreadingHTTPServer`; `8766` é apenas a porta direta principal do Termux, `8768` é recuperação explícita de conflito e o agent pode operar em `control-plane-only`.

O supervisor valida o PID recém-iniciado, `/proc/<pid>/cmdline`, diretório de execução e identidade do `/health`. A saúde HTTP também comprova a identidade do runtime Termux. Em modo sem endpoint HTTP, a saúde usa PID confirmado, `runtime-status.json` recente e último heartbeat bem-sucedido. O fallback SSH legado é opt-in e também só encerra PID previamente confirmado; não há `pkill -f phone_worker.py`.

O auto-update autoritativo agora é `phone_worker_bootstrap.py`, pequeno e baseado apenas na biblioteca padrão. Ele consulta um manifesto persistente autenticado, baixa uma release ZIP imutável por `source_hash`, valida HMAC/SHA-256/tamanho/manifesto/membros, extrai em staging com proteção contra traversal/symlink/zip bomb, roda `py_compile` e `bash -n`, promove a release atomicamente e só marca sucesso depois que o runtime reiniciado anuncia exatamente versão e hash esperados. Falha de boot/verificação restaura a release anterior. Estado, pareamento e `~/.phone-worker.env` permanecem fora da release.

A configuração usa `PHONE_WORKER_CONFIG_SCHEMA=2`. Migrações fazem backup, adicionam apenas chaves ausentes e preservam token, URL, perfil, roles, capabilities e desativações intencionais. Configuração que bloqueia control plane/update é reportada como `blocked_by_config`, com a chave responsável, sem imprimir segredo.

### Primeiro resgate de installations 1.10.x

Agents antigos não possuem o bootstrap independente e não podem receber de forma confiável um `phone_worker.py` que já ultrapassou o limite legado. Faça **uma vez** no Termux, a partir dos arquivos desta release:

```bash
cd ~/phone-worker
bash repair-phone-worker.sh
```

O script valida o env sem mostrar token, identifica listeners em 8766/8767/8768, executa o pull autoritativo, reinicia e confirma versão/hash; se a nova release não ficar saudável, restaura a anterior. Depois desse primeiro resgate, devices offline durante um deploy recuperam o target atual ao voltar, sem depender de job temporário.

## Patch 86.1: Kasane Teto leve no TTS Agent

A versão `1.10.38` adiciona a engine experimental `teto` ao phone worker. Ela é acionada pelo prefixo ASCII `'` no bot, mas só é anunciada em `available_engines` quando `PHONE_WORKER_TETO_ENABLED=true`, a voicebank UTAU, o resampler e o FFmpeg passam pela validação. Nenhuma voicebank ou binário de terceiros é incluído no repositório ou nos ZIPs de update.

O renderer é headless e reduzido: lê `oto.ini`, converte texto em aliases compatíveis, renderiza uma frase por vez, reutiliza fragmentos em cache e devolve WAV ao TTS Agent. Antes de sintetizar, bloqueia execução durante build/update pesado e verifica memória disponível, bateria e temperatura. Em qualquer indisponibilidade, o TTS Agent usa a engine normal do usuário como fallback, sem travar a fila do bot.

Configuração mínima no `~/.phone-worker.env`:

```env
CORE_WORKER_PROFILE=turbo
PHONE_WORKER_TETO_ENABLED=true
PHONE_WORKER_TETO_VOICEBANK_DIR=$HOME/voicebanks/kasane-teto
PHONE_WORKER_TETO_RESAMPLER_COMMAND=$HOME/bin/straycat
```

Valide antes de habilitar:

```bash
python ~/phone-worker/scripts/validate-teto-assets.py \
  --voicebank "$HOME/voicebanks/kasane-teto" \
  --resampler "$HOME/bin/straycat" \
  --render-test
```

## Patch 85.9: TTS direto worker → Discord voice

A versão `1.10.20` ativa o primeiro caminho direto controlado de TTS pelo worker: quando a rota worker está saudável e não há música local ativa competindo, a VPS continua como cérebro/comandos/UI, mas libera a posse da voz e envia o pedido `voice_agent_play_tts` para o worker. O worker usa o Music Agent como plano de voz, conecta/toca o TTS direto no Discord e reporta o resultado de volta. Se falhar, a VPS usa o fallback normal.

Novas peças: task `voice_agent_play_tts` no phone worker e ação `voice_tts` no Music Agent (`0.3.24`). O caminho antigo de síntese worker→VPS→Discord continua como fallback; o worker não registra comandos, não mexe no banco e não vira o cérebro do bot.

## Patch 85.8: transferência controlada de posse da voz

A versão `1.10.19` mantém a arquitetura segura: a VPS segue como cérebro do bot e o worker controla apenas o plano de áudio/voz quando estiver autorizado. O Worker Voice Agent agora registra uma etapa intermediária de transferência (`voice_agent_prepare_transfer`, `voice_agent_begin_transfer`, `voice_agent_release_transfer` e `voice_agent_transfer_status`). O handoff continua chegando com dono `vps`; o worker só poderá usar a conexão de voz quando a VPS conceder explicitamente a posse para `worker`. O probe de conexão não ignora mais o dono atual da voz, mesmo em modo manual, evitando competição com a conexão `discord.py` da VPS.

Também foram adicionadas métricas para retries do TTS Agent quando o worker retorna ocupado/fila cheia, reduzindo quedas desnecessárias para fallback local/VPS em falhas transitórias.

## Patch 85.7: ownership de voz e probe seguro

A versão `1.10.18` mantém o Worker Voice Agent, o registro de sessão e o handoff temporário, mas corrige o dry-run para não competir com a conexão de voz real da VPS. O handoff agora carrega o dono atual da voz (`vps` por padrão) e o worker passa a tratar esse estado como `voice_handoff_received_waiting_transfer`: os dados temporários foram recebidos, mas a conexão direta só deve abrir quando houver transferência explícita de posse da voz para o worker.

`voice_agent_probe_connection` continua existindo para a etapa futura/manual de diagnóstico, mas não deve abrir Voice WebSocket/UDP automaticamente enquanto a VPS ainda está conectada/tocando/reconectando. A flag local nova `PHONE_WORKER_VOICE_AGENT_CONNECTION_AUTO_PROBE_ENABLED=false` documenta esse comportamento seguro. Na VPS, `WORKER_VOICE_AGENT_CONNECTION_AUTO_PROBE_ENABLED=false` mantém o probe automático desligado, sem reverter a arquitetura.

## Patch 85.6: conexão de voz dry-run do Worker Voice Agent

A versão `1.10.17` adiciona o primeiro teste controlado de conexão de voz do Worker Voice Agent. Depois que a VPS registra a sessão lógica e o handoff temporário, o worker pode iniciar `voice_agent_probe_connection`, abrir o Voice WebSocket do Discord com o `session_id`/endpoint/token temporário, esperar o `READY`, tentar o UDP discovery e fechar a conexão em seguida. Essa etapa **não toca áudio**, não recebe `DISCORD_TOKEN` geral e não transforma o worker no cérebro do bot; ela só valida que o plano de áudio do worker consegue iniciar a conexão de voz quando online.

Novas tasks diretas: `voice_agent_probe_connection`, `voice_agent_connection_status` e `voice_agent_clear_connection`. O painel `/vps` passa a exibir a linha de conexão dry-run com estado, etapa, WS ready, UDP e latência. A conexão é curta e fecha após o probe, preparando o próximo patch para manter a sessão viva e, depois disso, tocar TTS direto worker → Discord.

## Patch 85.5: handoff dry-run do Worker Voice Agent

A versão `1.10.16` adiciona o handoff temporário de voz em modo dry-run. A VPS continua como cérebro do bot, mas quando uma sessão de voz está ativa ela também envia ao worker os dados temporários necessários para a futura conexão de voz (`session_id`, endpoint e token temporário de voz). Esse handoff fica **somente em memória**, expira rápido e não é salvo no `voice-agent-state.json`. O `DISCORD_TOKEN` geral do bot continua sem ser enviado ao worker.

Novas tasks diretas: `voice_agent_register_handoff`, `voice_agent_clear_handoff` e `voice_agent_handoff_status`. O painel `/vps` agora mostra sessão lógica e handoff separadamente, com presença de session/endpoint/token temporário, sem expor valores crus. A transmissão direta worker → Discord ainda fica desligada por padrão; esta etapa só prova que o worker recebeu o material de voz certo para o próximo patch abrir Voice WebSocket/UDP de forma controlada.

## Patch 85.4: registro de sessão do Worker Voice Agent

A versão `1.10.15` passa a aceitar as tasks `voice_agent_register_session`, `voice_agent_clear_session` e `voice_agent_guild_status`. A VPS continua como cérebro do bot e apenas registra no worker, quando ele está saudável, qual guild/canal de voz está em uso. Esse registro é uma etapa segura antes do TTS direto worker → Discord: ele não envia `DISCORD_TOKEN` e não persiste o voice token bruto.

O `voice_agent` agora mostra `shared_session_ready`, quantidade de sessões, guilds ativas e uma prévia da última sessão registrada. Enquanto `PHONE_WORKER_VOICE_AGENT_DIRECT_TTS_ENABLED=false`, isso serve só para estado/handoff e painel; a reprodução continua no caminho seguro atual.


## Patch 85.3: base do Worker Voice Agent

A versão `1.10.14` também passa a expor `voice_agent` em `/health`, `/status` e `/local/status`, além da task direta `voice_agent_status`. Essa etapa **não** faz o worker controlar o bot inteiro e ainda não ativa TTS direto worker → Discord por padrão. Ela cria a base de telemetria/contrato para o próximo caminho: VPS continua sendo o cérebro do bot, enquanto o worker turbo vira o plano de voz/áudio compartilhado para Música + TTS quando estiver saudável.

O `voice_agent` junta o estado do `music_agent` e do `tts_agent`, mostra se a sessão compartilhada está preparada, se o ducking Música/TTS está possível, quais pendências ainda existem e se o TTS direto está apenas em preparação ou pronto. Variáveis locais do worker: `PHONE_WORKER_VOICE_AGENT_ENABLED`, `PHONE_WORKER_VOICE_AGENT_SHARED_SESSION_ENABLED`, `PHONE_WORKER_VOICE_AGENT_DIRECT_TTS_ENABLED` e `PHONE_WORKER_VOICE_AGENT_DIRECT_MUSIC_ENABLED`. Na VPS existem flags espelhadas de roadmap (`WORKER_VOICE_AGENT_*`) para o painel/planejamento, mas a transmissão direta de TTS pelo worker continuará desativada até a etapa própria de voz.

## Patch 85.2: TTS Agent / rota worker

A versão `1.10.14` adiciona as tasks diretas `tts_agent_status` e `tts_agent_synthesize` e expõe `tts_agent` em `/health`, `/status` e `/local/status`. Quando o worker turbo está online, saudável e com alguma engine TTS pronta, a VPS pode trocar o modo do TTS para `worker` sem testar o celular a cada frase. Se o health falhar, se o agent ficar velho ou se a síntese falhar repetidamente, a VPS volta para o modo `vps` por cooldown e tenta recuperar pelo health loop.

O TTS Agent reutiliza as engines já conhecidas do worker: `piper` quando há modelo/config local, `edge` quando `edge-tts` está instalado e `gtts` quando disponível. O Piper continua usando o cache grande local do worker; a VPS ainda mantém seu cache próprio e consulta o cache remoto como segunda camada.

Textos longos passam a ser divididos em partes menores pela VPS. Isso permite começar a reprodução pelo primeiro bloco e usar o prefetch já existente para preparar o próximo bloco enquanto o áudio atual toca, sem esperar sintetizar a mensagem inteira antes de falar.

Variáveis principais da VPS: `TTS_WORKER_AGENT_ENABLED`, `TTS_WORKER_AGENT_HEALTH_INTERVAL_SECONDS`, `TTS_WORKER_AGENT_STALE_SECONDS`, `TTS_WORKER_AGENT_FAILURE_THRESHOLD`, `TTS_WORKER_AGENT_FAILURE_COOLDOWN_SECONDS`, `TTS_WORKER_AGENT_SYNTH_TIMEOUT_SECONDS`, `TTS_WORKER_AGENT_PREFERRED_ENGINE`, `TTS_LONG_TEXT_CHUNK_ENABLED`, `TTS_LONG_TEXT_CHUNK_MAX_CHARS` e `TTS_LONG_TEXT_CHUNK_MAX_PARTS`. No worker, use `PHONE_WORKER_TTS_AGENT_ENABLED`, `PHONE_WORKER_TTS_AGENT_ENGINE`, `PHONE_WORKER_TTS_AGENT_CONCURRENCY`, `PHONE_WORKER_TTS_AGENT_TIMEOUT_SECONDS` e `PHONE_WORKER_TTS_AGENT_MAX_TEXT_LENGTH`.


## Piper no Termux

O prefixo `%` seleciona o Piper no Termux. A voz Dii e seu cache são
gerenciados pelo Worker. Veja [instalação e síntese](README-PIPER.md).

## Patch 84.7: benchmark TTS turbo

A versão `1.8.9` adiciona a task direta `tts_synthesize_benchmark`, restrita ao perfil `turbo` com as capacidades `tts-synth` e `tts-benchmark`. Ela sintetiza áudio curto por `edge` ou `gtts` e devolve o MP3 para a VPS medir o tempo total real do worker, incluindo ida, síntese, retorno e validação. O worker não vira dependência do TTS: se estiver offline, lento ou sem dependência local, a VPS continua sintetizando sozinha e o relatório informa a falha curta.

## Patch 84.3: hotfix de atualização do agent e painel

A versão `1.8.5` reforça o fluxo de atualização do phone-worker e evita que o painel/automação continuem usando um agent antigo depois de aplicar um patch. O painel da VPS agora mantém ações essenciais visíveis para o phone-worker direto, esconde o botão de acordar quando já existe worker online e deixa o build manual disponível mesmo quando ainda não há celular pareado pelo APK.

## v1.7.8 — autostart ao abrir Termux e sshd auto-heal

A versão `1.7.8` alinha o agent ao Patch 47. Além do Termux:Boot, o update/boot_repair agora instala um bloco gerenciado em `~/.bashrc` e `~/.profile` para disparar o watchdog silenciosamente quando o Termux é aberto. Isso corrige o caso em que o usuário abre o Termux e cai só na tela inicial sem `watch-phone-worker.sh`, `phone_worker.py` ou `sshd` rodando.

O watchdog também tenta iniciar `sshd` automaticamente quando o binário existe e a porta configurada não está ouvindo. O heartbeat passa a reportar `shell_autostart` para o painel diferenciar: VPN ok, Termux aberto, mas canal local parado.

## v1.7.7 — diagnóstico de wake e canal SSH/HTTP real

A versão `1.7.7` alinha o agent ao Patch 46. O heartbeat agora informa melhor o canal de wake: watchdog local, `sshd`, porta configurada e resumo do SSH no Termux. A VPS passa a diferenciar `porta worker fechada`, `SSHD parado`, `sem rota`, `timeout`, `token errado` e `SSH/auth falhou`, em vez de mostrar apenas “SSH falhou”.

O botão **Acordar phone-worker** usa o watchdog oficial quando consegue entrar por SSH e registra probes HTTP/SSH redigidos no painel. Se o Android matar Termux/SSHD, o painel deve explicar que o canal remoto está indisponível e que o watchdog local precisa manter o worker vivo.

## v1.7.6 — comunicação confiável e auto-update garantido

A versão `1.7.6` alinha o agent ao Patch 45. O worker continua usando watchdog local, mas a VPS agora também reavalia mismatch de versão em cada heartbeat/poll e agenda `worker_update` mesmo se a pendência antiga tiver sumido. O agent mantém resultado pendente em disco e reenvia quando a rota/VPN voltar, evitando jobs invisíveis.

O `worker_update` aplica os arquivos whitelisted em `~/phone-worker`, repara o boot para apontar ao watchdog, persiste resultados pendentes em disco e reinicia mesmo se a rota para a VPS cair antes da confirmação. Ao reconectar, o worker reenvia o resultado pendente e o painel consegue mostrar versão atual vs. versão esperada. Diretórios duplicados como `~/phone-worker-install` são reportados com caminho exato; se estiverem inativos, não bloqueiam o estado principal do worker.

## O que ele expõe

- `GET /health` e `GET /status`: saúde do worker.
- `GET /local/status`: status local do agent.
- `POST /local/profile`: atualiza o perfil e as capacidades locais do agent.
- `POST /task`: tarefas opcionais diretas usadas por partes antigas da VPS.
- polling seguro no registry da VPS:
  - `POST /core-worker/jobs/poll` na VPS para buscar job pendente;
  - `POST /core-worker/jobs/result` na VPS para devolver resultado.
- `POST /task`: tarefas opcionais:
  - `ping`
  - `sha256`
  - `zip`
  - `text_stats`
  - `log_extract`
  - `log_summary` para resumir logs, contar erros e agrupar mensagens repetidas
  - `ffprobe_media` quando `ffprobe` estiver disponível junto do ffmpeg
  - `ffmpeg_convert` quando `ffmpeg` estiver instalado no Termux.

As rotas remotas (`/health`, `/status` e `/task`) usam token. As rotas `/local/*` exigem localhost e, em modo SSH, o token do worker. Para rotas remotas, use:

```txt
Authorization: Bearer <PHONE_WORKER_TOKEN>
```

ou:

```txt
X-Phone-Worker-Token: <PHONE_WORKER_TOKEN>
```


## Instalação no Termux

Copie esta pasta para o celular e rode:

```bash
cd ~/phone-worker-install
bash install.sh
nano ~/.phone-worker.env
nohup bash ~/phone-worker/watch-phone-worker.sh >> ~/phone-worker/phone-worker-watch.log 2>&1 &
```

O `install.sh`, `bootstrap-phone-worker.sh` e o job `boot_repair` criam `~/.termux/boot/10-core-worker` apontando para esse watchdog. Não edite scripts manualmente; aplique sempre patches pelo fluxo da VPS/GitHub.

## Variáveis da VPS

No `.env` da VPS:

```env
PHONE_WORKER_ENABLED=true
PHONE_WORKER_HOST=100.x.y.z
PHONE_WORKER_PORT=8766
PHONE_WORKER_TOKEN=troque_essa_chave
PHONE_WORKER_SSH_USER=u0_a000
PHONE_WORKER_SSH_PORT=8022
PHONE_WORKER_START_COMMAND=/data/data/com.termux/files/home/phone-worker/start-phone-worker.sh
```

O timer da VPS chama `scripts/phone-worker-watch.sh` para manter o worker acordado quando possível. O bot também tem um loop de auto-wake seguro para workers offline com responsabilidades importantes. Por padrão ele tenta a cada 60 segundos e não para por causa de falha anterior.

```env
CORE_WORKER_AUTO_WAKE_ENABLED=true
CORE_WORKER_AUTO_WAKE_INTERVAL_SECONDS=60
CORE_WORKER_WAKE_CONFIRM_SECONDS=8
# O botão manual ignora cooldown; o timer/loop automático respeita este valor.
PHONE_WORKER_KICK_COOLDOWN_SECONDS=60
```

Variáveis opcionais usadas pelos diagnósticos do bot:

```env
PHONE_WORKER_QUICK_STATUS_ENABLED=true
PHONE_WORKER_QUICK_STATUS_TIMEOUT_SECONDS=1.2
PHONE_WORKER_LOG_SUMMARY_TIMEOUT_SECONDS=7
PHONE_WORKER_LOG_SUMMARY_MAX_INPUT_MB=8
PHONE_WORKER_LOG_SUMMARY_MAX_RECENT=12
PHONE_WORKER_LOG_SUMMARY_MAX_TOP=12
```
## Conversão de áudio para TTS

Além dos diagnósticos, a VPS pode usar o phone-worker para preparar áudio curto de TTS e alimentar o fluxo direto do Music Agent/FFmpeg. Lavalink/NodeLink não fazem mais parte do worker. Isso é opcional e tem fallback local automático.

```env
MUSIC_TTS_PHONE_WORKER_CONVERT_ENABLED=true
MUSIC_TTS_PHONE_WORKER_CONVERT_TIMEOUT_SECONDS=3.5
MUSIC_TTS_PHONE_WORKER_CONVERT_MAX_MB=8
```

Se o celular estiver offline, lento ou falhar no `ffmpeg`, a VPS converte localmente e o TTS continua funcionando.


## Pareamento no Core Worker registry

Depois do painel `workers`, o phone-worker pode entrar no registry multi-worker da VPS e deixar de aparecer apenas como worker direto/legacy.

Fluxo recomendado:

1. No Discord, use `workers` na guild privada.
2. No guia do painel, siga a configuração SSH. Gere um código temporário caso precise fazer o pareamento manual.
3. No Termux atualizado, rode:

```bash
~/phone-worker/pair-phone-worker.sh CORE-XXXX http://127.0.0.1:19000
```

Também é possível fazer direto pelo Python:

```bash
cd ~/phone-worker
python phone_worker.py --pair CORE-XXXX --vps-url http://127.0.0.1:19000
```

O script chama `POST /core-worker/pair`, salva `CORE_WORKER_ID`, `CORE_WORKER_TOKEN`, `CORE_WORKER_VPS_URL`, ativa heartbeat/jobs em `~/.phone-worker.env` e nunca imprime o token. Depois do pareamento, inicie o watchdog oficial:

```bash
nohup bash ~/phone-worker/watch-phone-worker.sh >> ~/phone-worker/phone-worker-watch.log 2>&1 &
```

Teste manual sem iniciar servidor novo:

```bash
cd ~/phone-worker
python phone_worker.py --heartbeat-once
python phone_worker.py --jobs-once
```

O heartbeat envia saúde, bateria, rede e status dos serviços. O registry
distribui tarefas de áudio, diagnóstico, manutenção do agent e reparo do boot.
O token local fica no `~/.phone-worker.env`. A VPS guarda apenas seu hash.

## Supervisor local e anti-duplicação

O `watch-phone-worker.sh` é o supervisor persistente local e chama `start-phone-worker.sh` para manter o agent vivo:

- usa lock para evitar duas inicializações ao mesmo tempo;
- mata processos antigos/duplicados de `phone_worker.py` antes de iniciar;
- grava PID em `~/phone-worker/phone-worker.pid`;
- grava status curto em `~/phone-worker/phone-worker.status`;
- rotaciona logs quando passam de `PHONE_WORKER_LOG_MAX_BYTES`;
- `start-phone-worker.sh` inicia com `nohup` sem depender de `tmux`;
- se o arquivo `phone_worker.py` no disco estiver em versão mais nova que o processo vivo, o start força restart para aplicar o update;
- o watchdog segura wake-lock, tem lock/pid próprio e tenta novamente a cada intervalo configurado, mesmo quando houver falha.

Variáveis úteis no `~/.phone-worker.env`:

```env
PHONE_WORKER_LOG_FILE=/data/data/com.termux/files/home/phone-worker/phone-worker.log
PHONE_WORKER_PID_FILE=/data/data/com.termux/files/home/phone-worker/phone-worker.pid
PHONE_WORKER_STATUS_FILE=/data/data/com.termux/files/home/phone-worker/phone-worker.status
PHONE_WORKER_LOG_MAX_BYTES=1048576
PHONE_WORKER_START_KILL_DUPLICATES=true
PHONE_WORKER_WATCH_LOCK_DIR=/data/data/com.termux/files/home/phone-worker/.phone-worker-watch.lock
PHONE_WORKER_WATCH_PID_FILE=/data/data/com.termux/files/home/phone-worker/phone-worker-watch.pid
PHONE_WORKER_PENDING_RESULTS_FILE=/data/data/com.termux/files/home/phone-worker/phone-worker-pending-results.json
PHONE_WORKER_WATCH_MAX_BACKOFF_SECONDS=60
```

No painel `workers`, a ação **Status serviços** mostra PID, duplicados, runtime e logs. Se aparecer `runtime atenção`, use **Manutenção → Reiniciar worker** ou **Manutenção → Reparar scripts**.

## Boot automático pós-reboot

O `install.sh`, o `bootstrap-phone-worker.sh`, o sync da VPS e a ação **Reparar boot automático** criam/reparam:

```bash
~/.termux/boot/10-core-worker
```

Esse script é lido pelo app **Termux:Boot** quando o Android inicia. Ele espera alguns segundos, segura wake-lock quando possível e chama `~/phone-worker/watch-phone-worker.sh`. Boot que chama apenas `start-phone-worker.sh` é considerado incompleto.

Depois de instalar/reparar, abra o app **Termux:Boot** uma vez e, no Android/MIUI, libere inicialização automática e bateria sem restrição para:

- Termux
- Termux:Boot
- Termux:API
- Tailscale, somente quando estiver usando o transporte legado por VPN

O painel `workers` mostra `boot ok`, `boot faltando` ou `boot incompleto`. Se aparecer faltando/incompleto, use **Manutenção → Reparar boot automático**.

## Controle seguro de serviços

O painel `workers` agora consegue criar jobs para serviços whitelisted do celular:

- `phone-worker`: status, start, stop e restart do agente atual. Para `stop`/`restart`, o worker responde primeiro à VPS e só depois agenda a ação para não deixar o job preso.
- `phone-worker-watch`: start, stop, restart e status do watchdog local persistente, usando pid/lock próprio e `tmux` apenas como compatibilidade quando existir.
- `tailscale`: diagnóstico/status apenas. Se você usa o app oficial do Tailscale no Android, start/stop continuam sendo feitos pelo próprio app/VPN do Android; o worker só testa conectividade e mostra se a VPS é alcançável.

Ações no painel privado `workers`:

- **Saúde**: cria `worker_self_check`.
- **Logs**: cria `worker_logs`.
- **Tailscale**: cria `tailscale_status`.
- **Status serviços**: cria `service_status`.
- **Iniciar/Parar watchdog**: controla a sessão `phone-worker-watch`.
- **Reiniciar/Parar worker**: controla o `phone-worker` atual com ação deferida.


## Auto-update seguro do phone-worker

A VPS publica a release sempre que o updater altera os arquivos do Worker.
`CORE_WORKER_TERMUX_AUTOMATION_ENABLED` pode controlar essa automação e o
reparo de boot. Instalações existentes ainda aceitam
`CORE_WORKER_TERMUX_BOOTSTRAP_BUILDER_ENABLED` como nome de configuração antigo.

O painel privado `workers` agora tem **Atualizar worker**. Esse botão executa `scripts/sync-phone-worker.sh` na VPS para copiar a versão atual desta pasta para o Termux via SSH e reiniciar o worker. Ele não copia `~/.phone-worker.env` e não envia tokens para o GitHub.

Workers pareados no registry que já declaram suporte a `worker_update` também podem receber o job **Atualizar agent**. Esse job só grava arquivos whitelisted:

- `phone_worker.py` em `~/phone-worker/`;
- `install.sh`, `README.md` e `phone-worker.env.example` em `~/phone-worker/`;
- `start-phone-worker.sh`, `watch-phone-worker.sh` e `pair-phone-worker.sh` em `~/phone-worker` e também no `$HOME` por compatibilidade.

O update confere `sha256`, faz backup `.bak` quando possível e, por padrão, reinicia o phone-worker só depois de responder o resultado para a VPS.

Variáveis locais opcionais:

```env
PHONE_WORKER_SELF_UPDATE_ENABLED=true
PHONE_WORKER_UPDATE_RESTART=true
PHONE_WORKER_UPDATE_MAX_FILE_BYTES=786432
PHONE_WORKER_UPDATE_MAX_TOTAL_BYTES=2097152
PHONE_WORKER_UPDATE_ARCHIVE_MAX_BYTES=8388608
PHONE_WORKER_UPDATE_DOWNLOAD_TIMEOUT_SECONDS=60
CORE_WORKER_JSON_RESPONSE_MAX_BYTES=4194304
```


## Onboarding rápido de novo celular

Use o [guia SSH](../../oci/SSH-PHONE.md) para preparar um segundo telefone.
O pareamento manual usa um código temporário do painel `workers`. Execute no
Termux depois de ativar a conexão SSH.

```bash
bash ~/phone-worker/bootstrap-phone-worker.sh CORE-XXXX http://127.0.0.1:19000 "Core Worker 2" turbo
```

O bootstrap grava a credencial em `~/.phone-worker.env`, inicia o agent e envia
o heartbeat. Os perfis disponíveis são `leve`, `midia`, `completo` e `turbo`.
O perfil `turbo` habilita a rota de áudio com Music Agent e TTS. Instalações com
o perfil antigo `builder` carregam as capacidades de `completo`.

Com 2 ou mais workers online, o painel `workers` libera **Melhor worker disponível** e **Teste failover**. Jobs sem alvo fixo são entregues para qualquer worker compatível; se um job em execução perder lease, ele volta para a fila e outro worker compatível pode assumir.
