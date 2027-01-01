# Clique de feedback no núcleo híbrido

A bancada da [#59](https://github.com/KyverKyvernitis/tts-bot/issues/59) usa um núcleo Rust e um auxiliar Python persistente. Somente o núcleo decide qual resposta entregar. O exemplo escreve NDJSON local. Não há cliente conectado ao Discord, credenciais, escrita em banco ou execução do botão que conclui o atendimento.

## Executar a partir da raiz

Requer Linux, o Rust do projeto e Python 3.11 ou superior. Versões ensaiadas em Python 3.12.14 com `discord.py==2.7.1`, `pymongo==4.20.3` e, para medições e testes entre processos, `psutil==7.2.2`. A cog importa PyMongo. A fonte de teste é local e somente leitura.

```bash
set -eu
cargo build --locked -p bot --example legacy_feedback
(
  dir=$(mktemp -d)
  python3 -I -B -u hybrid/python/feedback.py --socket "$dir/feedback.sock" --stats "$dir/stats.json" &
  helper=$!
  cleanup() {
    kill "$helper" 2>/dev/null || true
    wait "$helper" || true
    rm -f "$dir/feedback.sock" "$dir/.feedback.sock.lock" "$dir/stats.json"
    rmdir "$dir"
  }
  trap cleanup EXIT
  for i in {1..100}; do
    test ! -f "$dir/stats.json" || break
    kill -0 "$helper"
    sleep 0.05
  done
  test -S "$dir/feedback.sock"
  "${CARGO_TARGET_DIR:-target}/debug/examples/legacy_feedback" --socket "$dir/feedback.sock" \
    < crates/bot/tests/legacy_gateway.ndjson
  cat "$dir/stats.json"
)
```

O primeiro pedido do [arquivo de exemplo](../../crates/bot/tests/legacy_gateway.ndjson) é a linha publicada na [#56](https://github.com/KyverKyvernitis/tts-bot/issues/56#issuecomment-8235436079). A resposta esperada é

```json
{"v":1,"event_id":"101","status":"ok","action":"resolve_confirmation","ephemeral":true,"protocol":"42"}
```

| Evento | Situação | Ação efêmera |
|---|---|---|
| 101 | Atendimento 42 aberto e ator autorizado | `resolve_confirmation` |
| 102 | Sem permissão | `denied` |
| 103 e 104 | Encerrado e inexistente | `unavailable` |
| 105 e 106 | `FDB-000045` com a mensagem correta e depois com outra mensagem | `resolve_confirmation` e `unavailable` |
| 107 e 108 | Protocolo 44 no fórum da guilda 2 e tentativa pela guilda de origem 1 | `resolve_confirmation` e `unavailable` |

O envio de uma cog usa `guild_id` para o servidor em que o atendimento nasceu. O clique v1 usa `guild_id` para o servidor do fórum. A coleção de ensaio distingue os dois com `forum_guild_id`. Em dados reais, essa associação precisa vir de uma fonte confiável junto do tópico e da publicação inicial.

## Interface da #56

O receptor autentica o evento, escolhe uma única rota e calcula a autorização e o tempo restantes. No caso de `feedback:resolve:<protocolo>`, passa os bytes do [contrato da #26](https://github.com/KyverKyvernitis/tts-bot/issues/26#issuecomment-8234946994) à [ponte Rust](../../crates/bot/src/legacy/mod.rs). Mantenha uma instância por núcleo, inclusive quando o supervisor trocar o auxiliar.

```rust
use bot::legacy::{FeedbackAction, FeedbackRequest, LegacyBridge, LegacyError, Pending};

fn enqueue(bridge: &LegacyBridge, bytes: &[u8]) -> Result<Pending, LegacyError> {
    bridge.submit(FeedbackRequest::parse(bytes)?)
}

fn collect(pending: Pending) -> Result<FeedbackAction, LegacyError> {
    pending.wait()
}
```

Crie a ponte com `LegacyBridge::new(socket_path, 8)?`. A submissão não aguarda a cog. Colete a resposta em um consumidor dedicado, fora do heartbeat e do caminho de voz. `bridge.resolve(request)` combina as operações para um consumidor bloqueante. O prazo do núcleo continua valendo na coleta. O transporte de saída deve verificar o tempo restante antes de publicar. A entrega permite somente solicitar confirmação, negar ou indicar indisponibilidade.

O [exemplo](../../crates/bot/examples/legacy_feedback.rs) também aceita as operações de laboratório `observe`, `refresh` e `command` com `command.ping` da #51. Essas operações usam `bot::Replay` no Rust, sem abrir o socket. O controle local `{"op":"legacy.stats"}` mostra PID, tentativas, capacidade, ocupação, pico e pedidos em execução. Os cliques podem responder fora de ordem em relação ao ping. Correlacione pelo `event_id`. O exemplo recebe apenas eventos de teste já roteados. A seleção de rota e a deduplicação entre famílias pertencem ao receptor da #56.

## O que passa pelo socket

- Uma conexão Unix por pedido no mesmo processo Python. Diretório privado 0700, socket 0600. O arquivo estável `.feedback.sock.lock` protege apenas a abertura. O supervisor pode manter sua própria trava na pasta.
- Uma linha JSON UTF-8 com LF em cada sentido, até 65.536 bytes incluindo LF. O auxiliar aceita o pedido assim que lê a linha, rejeita sobras já presentes e nunca interpreta uma segunda. Ele fecha após a resposta. O cliente da #59 exige uma única linha concluída pelo fechamento da conexão.
- Os cinco IDs são inteiros positivos de até 64 bits em texto decimal canônico. O protocolo é literal, decimal ou no formato da cog `FDB-` com largura mínima de seis dígitos. `42` e `FDB-000042` são chaves distintas. O único verbo é `feedback.resolve_prompt`. O campo booleano `can_manage` representa a decisão confiável do receptor, nunca o texto de usuário.
- O relógio monotônico começa antes de analisar o pedido. O Rust limita o orçamento efetivo a 3.000 ms, desconta espera e conexão e confere o prazo também na retirada. Um erro técnico usa `status=error` e `code`, sem ação. Eventos malformados sem ID confiável podem ter `event_id=null`. Não há reenvio automático.
- A fila comporta de 1 a 256 esperas, além de uma execução. Após 4.096 recibos por instância a ponte recusa IDs novos. Falhas, recusas e fila cheia consomem o ID. Repetir o ID não repete o clique. A memória de recibos não sobrevive à saída do núcleo.
- Uma abertura bloqueada no sistema pode terminar depois do prazo, sem enviar o pedido. A ponte separa a abertura da escrita, verifica o dispositivo, o inode e o horário de mudança do nó e aceita uma nova geração durante um bloqueio. Duas aberturas presas simultaneamente causam `busy` até haver liberação. O auxiliar processa até 16 clientes e dispõe de uma vaga de até 50 ms para uma recusa identificada. Em excesso, fecha a conexão.

## Caminho da cog

[O auxiliar](feedback.py) chama [`FeedbackCog._restore_persistent_views`](../../cogs/feedback/cog.py) a cada início. O botão em [`FeedbackThreadView`](../../cogs/feedback/views.py) passa pelas verificações da view e chama `_ResolveButton.callback` → `ask_resolve_confirmation` → `ResolveConfirmationView`. Um clique sem publicação ativa chama o mesmo método da cog com uma coleção restrita ao vínculo. A cog decide a permissão antes de consultar o atendimento. O membro sintético representa a autorização já efetiva por meio de `manage_threads`.

A captura local exige uma resposta privada e verifica o ator e o protocolo da confirmação. O socket transporta somente a ação tipada. O parâmetro opcional `--stats` registra contadores e os componentes da última resposta em um arquivo privado, para comparação com o serializador do discord.py. Deixe-o desligado na medição. Nenhum teste chama `resolve_feedback`.

## Verificação

```bash
set -eu
python3 -I -B -m unittest discover -s hybrid/python/tests -v
python3 -B -m unittest discover -s tests -p test_ping_command.py
for profile in debug release; do
  opt=()
  if [[ "$profile" == release ]]; then opt=(--release); fi
  cargo test --locked -p bot "${opt[@]}"
  cargo clippy --locked -p bot --all-targets "${opt[@]}" -- -D warnings
  cargo build --locked -p bot --bins --examples "${opt[@]}"
  bin="${CARGO_TARGET_DIR:-target}/$profile"
  python3 -I -B crates/bot/tests/ping/differential.py "$bin/bot" --matrix
  python3 -I -B crates/bot/tests/legacy_backlog.py "$bin/examples/legacy_feedback"
  python3 -I -B crates/bot/tests/legacy/differential.py "$bin/examples/legacy_feedback"
  python3 -I -B crates/bot/tests/legacy/measure.py "$bin/examples/legacy_feedback"
done
```

O diferencial cobre a confirmação, as recusas, os Components V2, a verificação do ator, a pausa, a queda e a restauração das views. O medidor compara a execução direta em Python com a ponte real em duas fases de 600 eventos por rota, em série e em lotes de 24. A latência inclui espera e leitura da resposta pelo controlador. CPU e RSS não incluem o controlador. A soma dos RSS pode contar páginas compartilhadas duas vezes.

### Prova adicional com o supervisor

Para o ensaio opcional, compile separadamente `cargo build --locked -p bot` na [versão de Atlas `43ebc6f8`](https://github.com/KyverKyvernitis/tts-bot/commit/43ebc6f8c80cff6e3891431ecd75d7e38d488a3d). Na árvore da #59, passe o caminho absoluto desse binário a `python3 -I -B crates/bot/tests/legacy_supervisor.py "$ATLAS_BIN"`. O teste prepara dois pacotes temporários, inicia o cliente de Atlas com o auxiliar da #59 e verifica o clique, a interrupção do filho e a troca, reversão e reaplicação da cog. Apenas um comentário muda na cópia de teste. A fala e a reserva são estados do simulador. O cliente do supervisor e o adaptador Rust da #59 são exercitados separadamente.

Para desfazer a demonstração basta encerrar os processos locais e usar uma cópia da base `a2d609ffe93c6ff0dde8a3822da547a5c79fb4c0`. A supervisão, a conexão real ao Gateway, o orçamento da VPS e o piloto operacional ficam fora deste laboratório.
