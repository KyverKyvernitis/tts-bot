# osaka-music

Comparador offline do Music Agent para o [lote 03C](https://github.com/KyverKyvernitis/tts-bot/issues/33) e laboratório de [mistura PCM 04C](https://github.com/KyverKyvernitis/tts-bot/issues/50). O bot e o telefone continuam usando a execução atual. O comparador não abre chamadas, não emite áudio e não escreve nos dados do bot.

## Reprodução

Execute na raiz do workspace com o Rust fixado em `rust-toolchain.toml`. A comparação diferencial usa também `python3` local em arquitetura little-endian e os arquivos de referência do repositório.

```sh
cargo fmt -p osaka-music --check
cargo test --offline --locked -p osaka-music --all-targets
cargo test --offline --locked -p osaka-music --all-targets --release
cargo clippy --offline --locked -p osaka-music --all-targets -- -D warnings
```

O exemplo lê os [oito casos da coordenação](https://github.com/KyverKyvernitis/tts-bot/blob/5e22c0ae7009d91d100db51779c62fb7b2603ac8/tests/fixtures/rust-migration/v1/voice.json) pela entrada padrão. Com o objeto da coordenação disponível localmente, rode o comando abaixo. A branch 03C dispensa a cópia do arquivo comum.

```sh
git show 5e22c0ae7009d91d100db51779c62fb7b2603ac8:tests/fixtures/rust-migration/v1/voice.json |
  cargo run --offline --locked -p osaka-music --example compare_music
```

Cada caso recomeça do estado inicial, inclusive quando a substituição traz um valor nulo. O exemplo ordena por `(at_ms, seq)`, confere os campos de `expect` e usa os mesmos IDs em outro servidor como controle. A entrada representa escritas confirmadas e reservas sintéticas. Para testar o armazenamento e a fila, use também os comparadores de [03A](https://github.com/KyverKyvernitis/tts-bot/issues/31) e [03B](https://github.com/KyverKyvernitis/tts-bot/issues/32).

O leitor separa as gravações do painel dos efeitos observados por seção. Desligar em 8 e salvar desligado em 9 conserva o corte 8. O corte descarta uma admissão anterior à marca. A geração da fila invalida reservas antigas mesmo quando a revisão não muda. A revisão zero é válida sem corte. Os testes do leitor estão no próprio exemplo e rodam com `--all-targets`.

## Processo separado do worker

A [continuação da #58 sobre `9ad1bd7b`](lab/README.md) executa a sessão de música e fala em outro processo. O guia contém o comando de inicialização, o protocolo do pipe, os testes de 36 s e os limites da recuperação após a morte do mixer. Para rodar a bateria local a partir da raiz, use `sh crates/osaka-music/lab/worker.sh release test`.

## Sessão do worker na [fase híbrida #58](https://github.com/KyverKyvernitis/tts-bot/issues/58)

`worker::Workers` mantém uma sessão por par de bot e guilda. A mesma origem e geração recuperam o mixer existente com a posição, o ganho, a fila e o histórico. Uma geração nova só pode assumir depois do encerramento da antiga. O token da faixa invalida leituras atrasadas. O controle aceita pausa, retomada, anterior, salto, volume, parada da música e desconexão. Uma limpeza de fala conserva a faixa e sua posição.

O [transporte local](src/worker/control.rs) é injetável. `Request::send_at` envia um objeto JSON de até 64 KiB para `Worker::serve` e verifica a resposta da mesma troca. O campo `task` vale `music_agent_command`. Identificadores de wire seguem as regras do agente. Os campos locais conservam identidade, prazo e correlação. A consulta de recibo é uma extensão local v1. O agente Python atual não oferece essa consulta. A ligação só carrega controle e metadados. O PCM de 20 ms permanece no executor.

### Consumo e reentrada

1. Entregar `Operation::Tts` com o comando original. `fresh=true` indica uma intenção nova. A fila da #57 possui a reserva e o leitor. Vincular uma única vez em `Worker::prepare` com o carimbo e o motor observado. Uma recusa definitiva anterior ao leitor registra zero quadros e libera a próxima fala.
2. No callback síncrono de `VoiceSession::consume`, passar o quadro autorizado a `Worker::render` junto com a leitura da música. Se não houver entrega, renderizar a música uma vez. A espera anterior à primeira amostra deixa a música no ganho normal. Uma espera entre quadros mantém a redução. Somente um EOF limpo sinaliza fim normal com `&[]`. Para uma falha parcial, reconciliar a prova correspondente na origem.
3. Se cair o controle, consultar `voice.receipt(&playback)` no executor original e `Operation::Query` com um ID de consulta próprio e `target_command_id` da fala. Conferir bot, guilda, origem, geração, pedido e comando. `ok` confirma a troca. O resultado da fala está em `receipt`. Resposta perdida, ausência de recibo e `unknown` não autorizam outra partida.
4. Na limpeza, aplicar a barreira antes do quadro seguinte. O ACK de `cancel_tts` não conclui a fala. Aguardar `Ended(Cancelled)`, conferir o alvo de `voice.confirm_cancel` e só então confirmar no worker. Se a resposta se perder, consultar `voice.cancellation` na mesma origem antes de repetir a confirmação.

No [exemplo executável de reentrada](tests/mixer/hybrid.rs), o bot 41 e a guilda 42 mantêm o worker `w1`, geração 7. O controle cai após o primeiro quadro de `play`. Na reconexão, a origem informa `frames=300` e a consulta do mixer retorna `fresh=false`, `frames=300` e `receipt.outcome="unknown"`. A leitura segue no índice 300. Na limpeza `cut` aos 30 s, o executor confirma 1.500 quadros e cancelamento. Repetir a confirmação devolve a prova com `changed=false`. A música continua até o quadro 1.799.

### Como reproduzir

O [diferencial](tests/worker_differential.rs) usa a implementação Python da mesma árvore. A [injeção de falhas](tests/worker_recovery.rs) usa o transporte em memória. Na base fixa `a2d609ff` e na branch da #58, executar também os testes do pacote indicados acima e o ensaio original de 04B com FFmpeg no PATH.

```sh
sh crates/osaka-music/tests/mixer/paired.sh debug
sh crates/osaka-music/tests/mixer/paired.sh release
cargo test --offline --locked -p osaka-music --test worker_differential -- --nocapture
cargo test --offline --locked -p osaka-music --test worker_recovery --release
```

Para o teste conjunto, usar uma cópia descartável da #58 com apenas `crates/osaka-voice/` da [#57 em `6f45696b`](https://github.com/KyverKyvernitis/tts-bot/commit/6f45696b6dae2f37260ef178135df7ae98f734dc). O script liga as bibliotecas locais sem alterar os manifestos ou o lock.

```sh
sh crates/osaka-music/tests/mixer/hybrid.sh debug
sh crates/osaka-music/tests/mixer/hybrid.sh release
OSAKA_PACED=1 sh crates/osaka-music/tests/mixer/hybrid.sh release
```

O ensaio padrão compara os 960 pares L/R de cada quadro nas cinco trilhas de 36 s lógicos. O cronômetro inclui consumo, mistura e cópia do quadro local, após excluir os primeiros 100 quadros de cada trilha. A espera pelo leitor, a comparação das amostras e o controle ficam fora. O modo `OSAKA_PACED=1` agenda uma trilha de 1.800 quadros em intervalos de 20 ms e conta entregas tardias. A leitura de RSS em Linux inclui o processo do teste e exclui o processo filho FFmpeg. Os resultados não medem áudio ouvido no Discord.

Medição local com Rust 1.99.1, Python 3.12.16 e FFmpeg 7.1.6 em x86_64. Cada perfil incluiu 8.500 medições após o aquecimento e 9.000 verificações de quadros. Os valores de RSS são amostras no começo e no fim do processo de teste.

| Perfil | p50 | p95 | RSS inicial → final |
|---|---:|---:|---:|
| Debug | 447,217 µs | 1.793,493 µs | 2.560 → 4.532 KiB |
| Release | 15,884 µs | 50,138 µs | 2.052 → 3.208 KiB |

No modo cadenciado em release, os 1.800 quadros coincidiram em duas execuções. Houve sete quadros após o prazo de 20 ms com compilação concorrente e três na repetição sem compilação concorrente. As contagens de amostras não garantem cumprimento de prazo ou ausência de falhas audíveis no dispositivo.

A capacidade configurada limita as músicas em espera. O teste com capacidade dois mantém duas faixas pendentes e três comandos registrados após 1.024 reentregas e 1.024 consultas de estado. A fila volta a zero após dois saltos. O diário em memória cresce com comandos mutáveis distintos. Não há retenção de PCM por comando nem persistência do diário após encerrar o processo.

### Reversão sem repetir fala

Suspender novas admissões e consultar o executor de origem. Manter a fonte ativa até o terminal ou cancelar e aguardar prova de interrupção. Não repor trechos já consumidos. Se o resultado permanecer incerto, manter a fala bloqueada para reconciliação. Guardar o token e a posição confirmada da música antes de desconectar. Só depois da liberação do dono anterior voltar ao executor da base `a2d609ff` em nova geração, com os pedidos ainda pendentes e a posição verificada. Descartar a cópia conjunta. Este laboratório não implementa transferência automática entre processos.

## Mixer PCM do worker em 04C

`WorkerMixer::attach` exige uma sessão de `Playback` com o mesmo bot, servidor, worker e geração. O consumidor usa o histórico dessa sessão. Um quadro de música válido avança a posição em 20 ms. Pausa e callbacks de uma faixa substituída não avançam a posição. O fim da faixa usa o token da leitura. Uma fala pode continuar sozinha.

### Entrega de fala pela [04B](https://github.com/KyverKyvernitis/tts-bot/issues/50#issuecomment-8202804534)

1. Manter a reserva original, o motor observado e o identificador de tentativa. Executar `PcmExecutor::read` fora da seção de consumo. O leitor entrega ao callback síncrono de `consume` um `&[u8; 3840]` em s16le a 48 kHz, com 960 pares L/R por quadro. O par `j` começa no byte `4*j`. O primeiro índice é zero. Silêncio completo é válido.
2. Dentro do callback, chamar `render` uma vez com a leitura de música e `SpeechFrame`. No índice zero o próprio consumidor registra o primeiro quadro por `Playback::consume_reserved`. Chamar esse método antecipadamente impediria o início. Os quadros seguintes precisam pertencer à tentativa ativa e chegar em ordem. Uma troca de rota ou perda de resposta mantém a fonte em andamento. Reiniciar o worker invalida o leitor anterior.
3. Em `Pending`, continuar a música sem fornecer fala. Só `Ended(Completed)` permite sinalizar fim normal com `pcm: &[]` e o próximo índice. A música ainda fica reduzida na leitura de fim e começa a voltar na seguinte. Sem música, esse evento de controle retorna `Audio::Idle`. O núcleo de DSP isolado conserva a última leitura silenciosa do Python.
4. Em cancelamento ou falha parcial, interromper a entrega de fala e reconciliar o resultado na origem. Uma limpeza bloqueia o quadro já lido. Após `Ended(Cancelled)`, obter a prova de `confirm` do executor original antes de `confirm_cancel`. Um ACK sozinho ou um EOF após o prazo não produz sucesso. A música continua mesmo quando `Rendered::speech` recusa a fala.

`MusicFrame::with_opus` recebe o pacote original e o PCM da mesma leitura de uma fonte já validada, apta à cópia e sem efeitos. Cada pacote passa por conferência de duração no TOC, tamanho e limite de bitrate. A cópia exige volume unitário e PCM inalterado byte a byte. Reserva, pausa ou processamento fixam o caminho em PCM até a troca de faixa. O laboratório não implementa codec Opus, filtros opcionais de graves ou realce vocal.

### Provas e custo

`mixer_differential` executa `AgentMixedAudioSource.read()` com fontes sintéticas, sem importar o bot. O modo padrão `Audioop` arredonda para baixo. O modo `Truncate` segue a conversão do Python para inteiro em direção a zero. Com Python 3.12 e `audioop` disponível, os dois modos são comparados separadamente. Sem o módulo, roda a comparação por truncamento. A tolerância é zero em cada modo, inclusive nas transições de ganho, na soma limitada e na interrupção após 480 pares. `mixer_continuity` confere cada par L/R nas cinco trilhas de 1.800 quadros com ganho unitário.

```sh
cargo test --offline --locked -p osaka-music --test mixer_differential -- --nocapture
cargo run --offline --locked -p osaka-music --example benchmark_mixer
cargo run --offline --locked -p osaka-music --example benchmark_mixer --release
```

Medição de `WorkerMixer::render` em x86_64 com Rust 1.99.1, 500 quadros de aquecimento e 1.800 medidos por cenário. Valores em microssegundos por quadro, com música a 80% e redução para 25% desse ganho durante a fala.

| Entrada | Debug p50 | Debug p95 | Release p50 | Release p95 |
|---|---:|---:|---:|---:|
| Música | 24,998 | 25,578 | 3,846 | 3,866 |
| Música e fala a 100% | 410,000 | 539,697 | 8,843 | 8,874 |
| Música e fala a 200% com limitador | 442,861 | 573,018 | 13,941 | 13,991 |

A medição inclui a checagem local da sessão e a mistura. Leitura, codec, transporte e dispositivo ficam fora do cronômetro. O tempo no telefone ainda precisa ser medido.

### Cruzamento opcional com o executor

Use uma cópia descartável com 04C e os arquivos de `crates/osaka-voice/` da [04B em `55485094`](https://github.com/KyverKyvernitis/tts-bot/commit/5548509448b07491e30f4807feb9a5e908ff9500), com `ffmpeg` local no PATH. O script compila o teste separado contra as bibliotecas dos dois pacotes. Mantém os manifestos e o lock intactos. A suíte normal de 04C roda de forma independente.

```sh
sh crates/osaka-music/tests/mixer/paired.sh debug
sh crates/osaka-music/tests/mixer/paired.sh release
```

O teste usa o replay nativo da 04B e compara as amostras entregues pelo mixer. Cobre corte antes da partida com dados já lidos, limpezas aos 12 e 34 s, limpeza aos 30 s com perda da confirmação terminal e fim normal aos 36 s. A prova isolada também cobre perda de resposta aos 30 s sem limpeza. Para reverter o laboratório, descarte a cópia e use a base `35c7ca29`. Não há estado de produção a migrar.

## Contrato com a fila na rodada 3

1. Antes da reserva, validar a rota, os IDs e o saldo com `Command::validate_route`. Na v1, a identidade viaja em campos próprios. Na rota atual, `CurrentReply::normalize` confere as duas chaves do intercâmbio recebido antes de recuperar os IDs originais. Preencher os campos ausentes com os do comando que está esperando a resposta eliminaria a proteção.
2. Passar a configuração por `Playback::observe_queue`. Submeter cada parte com `submit_via` e o carimbo `Admission` da fila. O pedido, grupo, motor autorizado, voz e formato permanecem iguais. Cada parte usa um token e cada tentativa usa um comando distinto. A parte seguinte só entra depois de `Completed` da anterior.
3. Registrar a síntese observada antes de consumir a reserva. No acesso exclusivo da fila ao primeiro quadro, chamar `consume_reserved` com comando, carimbo e imagem atual. Se a fila recusar o consumo, informar a transição por `observe_queue` ou a expulsão explícita por `revoke_reservation`. O recibo da origem distingue um descarte comprovado antes do quadro de um resultado incerto.
4. `acknowledge_cancel` confirma o processamento de c2. Apenas `confirm_cancel` com prova de interrupção pode encerrar a fala em curso como cancelada. `receipt(&play)` mantém o terminal de c1 mesmo se o ACK chegar depois. A barreira bloqueia as partes restantes da fala. Um novo vínculo exige saída confirmada do proprietário anterior e posse de uma geração mais nova.
5. Sem proprietário acessível, `request_track` guarda a ocorrência. `deliver_music` só admite a entrega em uma sessão existente. `stop_music` invalida as pendências, inclusive na reconexão. Capturar `history_cursor` ao consultar e fornecer o mesmo cursor a `receive_history` impede que um zero antigo apague o histórico atual.

### Identidade no telefone

Os limites originais são 80 caracteres no pedido e 96 no comando. `Wire::Current` conserva cada chave expandida que cabe. Para a chave que excede o limite, usa `r1-` ou `c1-` e os 64 dígitos hexadecimais minúsculos do SHA-256. O [vetor de Atlas](https://github.com/KyverKyvernitis/tts-bot/issues/33#issuecomment-7855462134) está em `tests/compact.rs`.

O cálculo concatena `osaka:wire:v1`, um byte zero, o byte `r` ou `c`, bot, servidor e geração como três inteiros u64 big-endian. Seguem o worker e o ID original em UTF-8, cada um com seu tamanho em bytes como u32 big-endian antes do valor. Cancelar na origem conserva a chave do pedido e recebe outra chave de comando. O diário local continua comparando o comando inteiro para detectar conteúdo conflitante.

### Recuperação e motor efetivo

Uma leitura incoerente suspende inícios no par bot e servidor. A restauração conserva a maior revisão pendente e a geração mínima da fila. Uma leitura coerente que satisfaça os dois limites permite retomar ou revoga a reserva se confirmar o corte. Trocar de dono de voz preserva a suspensão. Uma imagem antiga que registrou só a suspensão precisa de uma leitura autoritativa posterior à última aceita, pois não informa a revisão rejeitada.

Na [integração com 03B](https://github.com/KyverKyvernitis/tts-bot/issues/33#issuecomment-7856271328), manter o pedido original em `Speech.requested_engine` e usar a escolha autorizada de `Speech.effective_engine` em `Action::Play.engine`. Normalizar ambos os nomes na fronteira com a política da fila. Informar a `synthesized` o motor realmente observado. A fila pode consultar `progress(&cmd).effective_engine` e passar essa observação a `consume_synthesized`. A ausência de observação bloqueia a reserva até mesmo em `first_frame`. O fluxo direto sem reserva aceita a ausência de telemetria, mas também recusa divergência.

Quando a síntese diverge antes do quadro, a tentativa falha. Sem qualquer sinal de saída, o recibo é `FailedBeforeStart`. Com pacote ou áudio já observado, a origem precisa resolver `Unknown`. Se o quadro foi consumido e a confirmação se perdeu, esperar o recibo original mesmo após um corte ou `_clear`. Conferir `matches` e `validate` antes de encaminhar o resultado a `resolve_for` ou `resolve_dispatch` da fila. Uma prova remota de reprodução registra o que ocorreu e impede repetição.

## Decisões observáveis

- `Command::current_fields` projeta as chaves comuns ao Python. IDs do telefone usam inteiros de 64 bits. O prazo absoluto é medido em milissegundos. Cada salto desconta o tempo consumido. Um saldo abaixo do mínimo de transporte de um segundo impede o envio.
- `Playback` compara o comando inteiro em cada chave de bot, servidor e comando. A preferência de worker pode mudar sem transferir a fonte. Um resultado incerto mantém o pedido em aberto. Somente uma falha comprovada antes do primeiro quadro permite reconsiderar a mesma fala, com outro comando e o prazo original. A fila ainda decide se a reserva é válida.
- O resultado de tocar e a confirmação de cancelar têm IDs distintos. O estado de primeiro quadro pode ser desconhecido mesmo após parada confirmada. `ok` descreve conclusão da fala. O retorno de `confirm_cancel` confirma a interrupção ou a barreira para o pedido. A consulta individual de recibo é uma extensão do modelo. O status geral do legado não a substitui.
- `History` representa uma fila direta sem repetição automática, com até 25 ocorrências anteriores. O token muda a cada reprodução. Uma contagem remota zero confirmada invalida o espelho local. Uma contagem positiva não reconstrói dados ausentes.
- `VoicePath` mantém as operações comuns em caminhos mistos. Para usar a extensão, as três pontas precisam declarar suporte e a rota precisa de verificação de áudio simulada. `Job` verifica o transporte antes da reserva e correlaciona worker, job, tentativa e reserva em todos os retornos.
- `Lobby` revalida uma intenção autorizada pela frente 03A. Só admite o efeito na chamada local ociosa do mesmo canal. Uma nova conexão fica a cargo do fluxo atual. O primeiro pacote do giro libera a recarga apenas naquela geração. A duplicata de uma abertura é ignorada. Somente uma falha comprovada antes do pacote permite tentar o giro em uma nova abertura.

## Diferenças e limites

| Referência em `0776bbb3` | Garantia exercitada pelo candidato |
| --- | --- |
| O cancelamento antecipado expira aos 60 s em `agente/tts.py`. | A entrega aos 61 s de um orçamento de 90 s continua bloqueada após restaurar a sessão. |
| `agente/servidor.py` consulta o cache pelo ID de comando truncado. | O modelo rejeita IDs originais inválidos e conteúdo conflitante. Compacta só expansões longas de IDs válidos. |
| `agente/reproducao.py` pode agrupar chaves musicais consecutivas iguais. | O histórico conserva solicitantes e ocorrências diferentes da mesma URL. |
| Cinco tarefas de TTS anunciadas carecem de tratamento na fila. | O comparador recusa a reserva e conserva a possibilidade de uso pela rota direta. |

O reinício simulado serializa e recupera em memória o estado do próprio ensaio. As tabelas duram até o fim da sequência. Não há prova de gravação atômica, entrega entre processos, perfil real do telefone ou áudio ouvido. Para retirar a comparação, basta deixar de executá-la. A remoção do pacote e de sua entrada local no lock dispensa migração de estado.
