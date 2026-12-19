# osaka-music

Comparador offline do Music Agent para o [lote 03C](https://github.com/KyverKyvernitis/tts-bot/issues/33). O bot e o telefone continuam usando a execução atual. O comparador não abre chamadas, não emite áudio e não escreve nos dados do bot.

## Reprodução

Na raiz do workspace, com o Rust fixado em `rust-toolchain.toml`, os testes do pacote são autônomos.

```sh
cargo fmt -p osaka-music --check
cargo test --offline --locked -p osaka-music --all-targets
cargo clippy --offline --locked -p osaka-music --all-targets -- -D warnings
```

O exemplo lê os [oito casos da coordenação](https://github.com/KyverKyvernitis/tts-bot/blob/5e22c0ae7009d91d100db51779c62fb7b2603ac8/tests/fixtures/rust-migration/v1/voice.json) pela entrada padrão. Com o objeto da coordenação disponível localmente, rode o comando abaixo. A branch 03C dispensa a cópia do arquivo comum.

```sh
git show 5e22c0ae7009d91d100db51779c62fb7b2603ac8:tests/fixtures/rust-migration/v1/voice.json |
  cargo run --offline --locked -p osaka-music --example compare_music
```

Cada caso recomeça do estado inicial, inclusive quando a substituição traz um valor nulo. O exemplo ordena por `(at_ms, seq)`, confere os campos de `expect` e usa os mesmos IDs em outro servidor como controle. A entrada representa escritas confirmadas e reservas sintéticas. Para testar o armazenamento e a fila, use também os comparadores de [03A](https://github.com/KyverKyvernitis/tts-bot/issues/31) e [03B](https://github.com/KyverKyvernitis/tts-bot/issues/32).

O leitor separa as gravações do painel dos efeitos observados por seção. Desligar em 8 e salvar desligado em 9 conserva o corte 8. O corte descarta uma admissão anterior à marca. A geração da fila invalida reservas antigas mesmo quando a revisão não muda. A revisão zero é válida sem corte. Os testes do leitor estão no próprio exemplo e rodam com `--all-targets`.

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
