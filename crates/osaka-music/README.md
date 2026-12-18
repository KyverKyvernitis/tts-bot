# osaka-music

Comparador offline do Music Agent para o [lote 03C](https://github.com/KyverKyvernitis/tts-bot/issues/33). O bot e o telefone continuam usando a execução atual. O comparador não abre chamadas, não emite áudio e não escreve nos dados do bot.

## Reprodução

Na raiz do workspace, com o Rust fixado em `rust-toolchain.toml`, os testes do pacote são autônomos.

```sh
cargo fmt -p osaka-music --check
cargo test --locked -p osaka-music
cargo clippy --locked -p osaka-music --all-targets -- -D warnings
```

O exemplo lê os [oito casos da coordenação](https://github.com/KyverKyvernitis/tts-bot/blob/33ddc227c4e9f2f616f08a3ac047bc65d1c23569/tests/fixtures/rust-migration/v1/voice.json) pela entrada padrão. Com o objeto da coordenação disponível localmente, rode o comando abaixo. A branch 03C dispensa a cópia do arquivo comum.

```sh
git show 33ddc227c4e9f2f616f08a3ac047bc65d1c23569:tests/fixtures/rust-migration/v1/voice.json |
  cargo run --locked -p osaka-music --example compare_music
```

Cada caso recomeça do estado inicial, inclusive quando a substituição traz um valor nulo. O exemplo ordena por `(at_ms, seq)`, confere os campos de `expect` e usa os mesmos IDs em outro servidor como controle. A entrada representa escritas confirmadas e reservas sintéticas. Para testar o armazenamento e a fila, use também os comparadores de [03A](https://github.com/KyverKyvernitis/tts-bot/issues/31) e [03B](https://github.com/KyverKyvernitis/tts-bot/issues/32).

## Decisões observáveis

- `Command::current_fields` projeta as chaves comuns ao Python. IDs do telefone usam inteiros de 64 bits. O prazo absoluto é medido em milissegundos. Cada salto desconta o tempo consumido. Um saldo abaixo do mínimo de transporte de um segundo impede o envio.
- `Playback` compara o comando inteiro em cada chave de bot, servidor e comando. A preferência de worker pode mudar sem transferir a fonte. Um resultado incerto mantém o pedido em aberto. Somente uma falha comprovada antes do primeiro quadro permite reconsiderar a mesma fala, com outro comando e o prazo original. A fila ainda decide se a reserva é válida.
- O resultado de tocar e a confirmação de cancelar têm IDs distintos. O estado de primeiro quadro pode ser desconhecido mesmo após parada confirmada. `ok` descreve conclusão da fala. O retorno de `confirm_cancel` confirma a interrupção ou a barreira para o pedido. A consulta individual de recibo é uma extensão do modelo. O status geral do legado não a substitui.
- `History` representa uma fila direta sem repetição automática, com até 25 ocorrências anteriores. O token muda a cada reprodução. Uma contagem remota zero confirmada invalida o espelho local. Uma contagem positiva não reconstrói dados ausentes.
- `VoicePath` mantém as operações comuns em caminhos mistos. Para usar a extensão, as três pontas precisam declarar suporte e a rota precisa de verificação de áudio simulada. `Job` verifica o transporte antes da reserva e correlaciona worker, job, tentativa e reserva em todos os retornos.
- `Lobby` revalida uma intenção autorizada pela frente 03A. Só admite o efeito na chamada local ociosa do mesmo canal. Uma nova conexão fica a cargo do fluxo atual. O primeiro pacote do giro libera a recarga apenas naquela geração.

## Diferenças e limites

| Referência em `0776bbb3` | Garantia exercitada pelo candidato |
| --- | --- |
| O cancelamento antecipado expira aos 60 s em `agente/tts.py`. | A entrega aos 61 s de um orçamento de 90 s continua bloqueada após restaurar a sessão. |
| `agente/servidor.py` consulta o cache pelo ID de comando truncado. | O modelo rejeita IDs longos e conteúdo diferente sob a mesma chave. |
| `agente/reproducao.py` pode agrupar chaves musicais consecutivas iguais. | O histórico conserva solicitantes e ocorrências diferentes da mesma URL. |
| Cinco tarefas de TTS anunciadas carecem de tratamento na fila. | O comparador recusa a reserva e conserva a possibilidade de uso pela rota direta. |

O reinício simulado serializa e recupera em memória o estado do próprio ensaio. As tabelas duram até o fim da sequência. Não há prova de gravação atômica, entrega entre processos, perfil real do telefone ou áudio ouvido. Para retirar a comparação, basta deixar de executá-la. A remoção do pacote e de sua entrada local no lock dispensa migração de estado.
