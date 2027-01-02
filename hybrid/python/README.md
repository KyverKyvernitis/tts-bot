# Auxiliar compartilhado de feedback e ajuda

A [continuação da #59](https://github.com/KyverKyvernitis/tts-bot/issues/59#issuecomment-8291592730) parte de `9ad1bd7b`. O núcleo Rust admite o evento e decide a entrega. Um processo Python persistente usa as cogs de cada pacote. As únicas operações são `feedback.resolve_prompt` e `help.open`. Não há segundo Gateway, login ou envio a Discord nesta bancada.

Consulte o [inventário verificável](inventory/INVENTARIO.md) e o [método de contagem e classificação](inventory/README.md) para ver as rotas nativas, as duas provas da ponte e as adaptações pendentes, inclusive cargos e boas-vindas.

## Pacote da ajuda

Use Linux, Python 3.12, discord.py 2.7.1, PyMongo 4.20.3 e psutil 7.2.2. O inventário requer também as [dependências da descoberta](inventory/README.md). Execute na raiz do projeto com uma cópia local da [referência Python](https://github.com/KyverKyvernitis/tts-bot/tree/c8a182559f5fe5c012db4bb0536e289731ae3a21). A cópia é usada somente para leitura. A árvore Rust de partida tem um catálogo anterior, que altera a resposta a `cargos`, `autoCargos` e `entry:cargos` nas duas origens.

```bash
set -euo pipefail
lab=$(mktemp -d)
REF="$lab/ref"
mkdir "$REF"
git archive c8a182559f5fe5c012db4bb0536e289731ae3a21 | tar -x -C "$REF"
export OSAKA_TEST_PYTHON_REFERENCE="$REF"
python3 -I -B hybrid/python/bundle.py --reference "$REF" --output "$lab/pacote"
sample=crates/bot/tests/legacy/help.ndjson
head -n 1 "$sample" | python3 -I -B -u "$lab/pacote/hybrid/python/feedback.py" --stdio > "$lab/resposta"
tail -n 1 "$sample" | cmp - "$lab/resposta"
```

O [montador](bundle.py) exige uma pasta de destino nova, usa uma lista explícita de arquivos e cria `modules.json` com `{"modules":{"feedback":[],"utility":[]}}`. Use `--feedback-only` para a versão de uma família. O mesmo ponto de entrada aceita `--stdio` para o par anônimo do supervisor ou `--socket "$lab/feedback.sock"` para o socket por caminho. Sem manifesto habilitando `utility` ou se a importação falhar, o pedido de ajuda recebe `module_unavailable`. A sonda privada de feedback continua disponível. A troca de versão cria um novo auxiliar e conserva o núcleo.

### Contrato de abertura

O [par completo](../../crates/bot/tests/legacy/help.ndjson) contém a entrada e a saída de `/help ping`. Uma linha UTF-8 com LF por objeto. Cada sentido aceita até 65.536 bytes com LF.

| Campos | Regras |
|---|---|
| `v`, `op` | Inteiro 1 e texto `help.open`. |
| `event_id`, `guild_id`, `channel_id`, `actor_id` | Inteiros positivos de até 64 bits em texto decimal canônico. |
| `source`, `bot_prefix` | `prefix` ou `slash` e prefixo efetivo da admissão com 1 a 32 caracteres Unicode, sem espaços nem controles. |
| `subject`, `remaining_ms` | O índice usa `null`. Assuntos são texto de até 100 caracteres Unicode sem controles. Prazo inteiro de 0 a 3.000 ms. Zero já venceu. |
| Sucesso | `v=1`, `status=ok`, `action=help_card`, evento, ator e origem correspondentes, `ephemeral` verdadeiro só em slash, e `components` da view original. |
| Falha | `v=1`, `status=error`, `event_id` e `code`, sem ação. Nenhuma resposta incerta autoriza repetir ou trocar a rota. |

Os supervisores de Atlas em `68c4c8b3` e `776af5f8` aceitam até 4.000 caracteres no assunto e 256 bytes no prefixo. O contrato de ajuda acima é mais restrito. Se o envelope comum for válido e um argumento de ajuda estiver fora dos limites, o auxiliar devolve `invalid_request` com o mesmo `event_id`. O supervisor devolve `worker_rejected`, conserva o PID e recusa a repetição do evento. Um envelope inválido não fornece identidade confiável. O adaptador local da #59 recusa esses argumentos antes de abrir o socket.

[O registro](feedback.py) valida os campos antes de carregar a operação. A primeira abertura válida importa [o adaptador](help_service.py). Há uma instância de `Utility` por geração. Prefixo chama [`on_message`](https://github.com/KyverKyvernitis/tts-bot/blob/c8a182559f5fe5c012db4bb0536e289731ae3a21/utility/commands/help.py#L162) e slash chama [`help_command.callback`](https://github.com/KyverKyvernitis/tts-bot/blob/c8a182559f5fe5c012db4bb0536e289731ae3a21/utility/commands/help.py#L182). A construção do cartão cabe a [`Utility`](https://github.com/KyverKyvernitis/tts-bot/blob/c8a182559f5fe5c012db4bb0536e289731ae3a21/cogs/utility.py#L230). Uma captura local substitui a E/S, desliga a tarefa de ativação do worker e evita agendar expiração de mensagens fictícias. A trava e a limpeza de caches isolam os pedidos. Se a configuração mudar dentro dos cinco segundos de cache da referência, esta ponte usa o prefixo atual do evento autenticado.

A abertura v1 simula um membro sem privilégios, atividade musical, emojis externos ou IDs de comandos remotos. O [listener de interação](https://github.com/KyverKyvernitis/tts-bot/blob/c8a182559f5fe5c012db4bb0536e289731ae3a21/utility/commands/help.py#L94) é exercitado no controle Python com o autor e com terceiro. Navegação, exclusão, edição, autocomplete, restauração de cartões e equivalência para administradores ainda dependem de adaptação. A ausência de privilégios é deliberada. A cog não recebe credenciais, token de interação ou cargos.

### Consumidor Rust

O receptor escolhe a rota antes da submissão. Crie um `HelpAccess::new(guild, channel, actor, prefix, utility)` a partir do contexto autenticado do receptor. Use `revoke()` antes de substituir sessão, permissões, canal ou prefixo. O valor `utility` vem do receptor. Nunca construa uma autorização a partir da mensagem de um usuário.

```rust
use bot::legacy::{HelpAccess, HelpDelivery, HelpRequest, LegacyBridge, LegacyError, PendingHelp};

fn admit(bridge: &LegacyBridge, raw: &[u8], auth: &HelpAccess)
    -> Result<PendingHelp, LegacyError> {
    bridge.submit_help(HelpRequest::parse(raw)?, auth)
}

fn collect(ticket: PendingHelp) -> Result<HelpDelivery, LegacyError> {
    ticket.wait()?.into_delivery()
}
```

O [adaptador](../../crates/bot/src/legacy/help/mod.rs) desconta a espera, confere a concessão original e [valida os Components V2](../../crates/bot/src/legacy/help/components.rs), inclusive os controles vinculados ao ator, a origem e o link fixo do painel. A entrega deriva guilda, canal e ator do contexto. Serializar a entrega volta a conferir autorização e prazo. No cliente local, `flags` vale 32768 para prefixo e 32832 para slash com privacidade. A lista de menções permitidas é vazia. No Gateway de Atlas, o deferimento define a privacidade e a edição usa a flag de Components V2. O transporte final ainda deve verificar o orçamento ao enviar.

Para um transporte que já tenha sua própria admissão, `HelpRequest::encode(&auth)` autoriza uma única emissão e inclui LF. `validate(linha_com_lf, &auth)` consome o pedido. O dono desse transporte controla correlação, geração e reentrega. A ponte local por caminho usa a mesma fila e os mesmos 4.096 recibos para as duas famílias. O diário durável pertence à #56. O [cliente de ensaio](../../crates/bot/tests/legacy/help_lab.rs) simula a admissão e a revogação. Seus comandos locais não são uma API pública do Gateway.

## Feedback v1

### Executar a partir da raiz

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

## Transporte de feedback por socket

- Uma conexão Unix por pedido no mesmo processo Python. Diretório privado 0700, socket 0600. O arquivo estável `.feedback.sock.lock` protege apenas a abertura. O supervisor pode manter sua própria trava na pasta.
- Uma linha JSON UTF-8 com LF em cada sentido, até 65.536 bytes incluindo LF. O auxiliar aceita o pedido assim que lê a linha, rejeita sobras já presentes e nunca interpreta uma segunda. Ele fecha após a resposta. O cliente da #59 exige uma única linha concluída pelo fechamento da conexão.
- Os cinco IDs são inteiros positivos de até 64 bits em texto decimal canônico. O protocolo é literal, decimal ou no formato da cog `FDB-` com largura mínima de seis dígitos. `42` e `FDB-000042` são chaves distintas. O verbo desta família é `feedback.resolve_prompt`. O campo booleano `can_manage` representa a decisão confiável do receptor, nunca o texto de usuário.
- O relógio monotônico começa antes de analisar o pedido. O Rust limita o orçamento efetivo a 3.000 ms, desconta espera e conexão e confere o prazo também na retirada. Um erro técnico usa `status=error` e `code`, sem ação. Eventos malformados sem ID confiável podem ter `event_id=null`. Não há reenvio automático.
- A fila comporta de 1 a 256 esperas, além de uma execução. Após 4.096 recibos por instância a ponte recusa IDs novos. Falhas, recusas e fila cheia consomem o ID. Repetir o ID não repete o clique. A memória de recibos não sobrevive à saída do núcleo.
- Uma abertura bloqueada no sistema pode terminar depois do prazo, sem enviar o pedido. A ponte separa a abertura da escrita, verifica o dispositivo, o inode e o horário de mudança do nó e aceita uma nova geração durante um bloqueio. Duas aberturas presas simultaneamente causam `busy` até haver liberação. O auxiliar processa até 16 clientes e dispõe de uma vaga de até 50 ms para uma recusa identificada. Em excesso, fecha a conexão.

## Caminho da cog de feedback

[O auxiliar](feedback.py) chama [`FeedbackCog._restore_persistent_views`](../../cogs/feedback/cog.py) a cada início. O botão em [`FeedbackThreadView`](../../cogs/feedback/views.py) passa pelas verificações da view e chama `_ResolveButton.callback` → `ask_resolve_confirmation` → `ResolveConfirmationView`. Um clique sem publicação ativa chama o mesmo método da cog com uma coleção restrita ao vínculo. A cog decide a permissão antes de consultar o atendimento. O membro sintético representa a autorização já efetiva por meio de `manage_threads`.

A captura local exige uma resposta privada e verifica o ator e o protocolo da confirmação. O socket transporta somente a ação tipada. O parâmetro opcional `--stats` registra contadores e os componentes da última resposta em um arquivo privado, para comparação com o serializador do discord.py. Deixe-o desligado na medição. Nenhum teste chama `resolve_feedback`.

## Verificação

Na mesma sessão Bash da montagem do pacote, mantenha `REF` e `OSAKA_TEST_PYTHON_REFERENCE` definidos. O comando do ping requer o próprio diretório de testes no caminho de imports.

```bash
set -euo pipefail
python3 -I -B hybrid/python/inventory/generate.py --reference "$REF" --check
python3 -I -B -m unittest discover -s hybrid/python/tests -v
PYTHONPATH="$PWD:$PWD/tests" python3 -B -m unittest discover -s tests -p test_ping_command.py
python3 -I -B crates/bot/tests/legacy/help_differential.py --direct "$REF"
for profile in debug release; do
  opt=()
  if [[ "$profile" == release ]]; then opt=(--release); fi
  cargo test --locked -p bot "${opt[@]}" --no-fail-fast
  cargo test --locked --workspace "${opt[@]}" --no-fail-fast
  cargo clippy --locked -p bot --all-targets "${opt[@]}" -- -D warnings
  cargo build --locked -p bot --bins --examples "${opt[@]}"
  cargo build --locked -p guild-source --bin hybrid-gateway "${opt[@]}"
  bin="${CARGO_TARGET_DIR:-target}/$profile"
  bash crates/bot/tests/legacy/build_help_lab.sh "$profile"
  python3 -I -B crates/bot/tests/legacy/help_differential.py "$bin/help_lab" "$REF"
  python3 -I -B crates/bot/tests/legacy/help_update.py "$REF" "$bin/bot" "$bin/help_lab"
  python3 -I -B crates/bot/tests/legacy/help_measure.py "$bin/help_lab" "$REF" --runs 3
  python3 -I -B crates/bot/tests/ping/differential.py "$bin/bot" --matrix
  python3 -I -B crates/bot/tests/legacy_backlog.py "$bin/examples/legacy_feedback"
  python3 -I -B crates/bot/tests/legacy/differential.py "$bin/examples/legacy_feedback"
  python3 -I -B crates/bot/tests/legacy_supervisor.py "$bin/bot" --pair
  python3 -I -B crates/bot/tests/legacy_supervisor.py "$bin/bot"
  for named in "" --named; do
    python3 -I -B crates/bot/tests/hybrid/run.py "$bin/bot" --cog $named
    python3 -I -B crates/guild-source/lab/supervised.py "$bin/hybrid-gateway" $named
  done
done
```

- [O diferencial](../../crates/bot/tests/legacy/help_differential.py) gera cartões pelos listeners originais em outro processo e verifica detalhes, categorias, assuntos inválidos, Unicode, privacidade, permissões e alternância entre guildas. `--direct` compara o auxiliar nos dois transportes. Com o cliente Rust, compara também as entregas e testa revogação, resposta vencida, perda do processo, troca de rota e pacote de uma família.
- [A medição](../../crates/bot/tests/legacy/help_measure.py) alterna a ordem dos pacotes em três repetições. Aquece com 60 feedbacks e mede 300. Na segunda configuração, mede a primeira ajuda e repete no mesmo PID com as duas famílias carregadas. Depois de 20 aquecimentos por rota, mede 300 eventos por rota em série e 300 em lotes de 12. Registra p50/p95 em microssegundos por série e mediana por célula, sem misturar processos. O custo inclui o cliente NDJSON, a decisão Rust e o socket. RSS e PSS são amostras em KiB por processo, sem o controlador. Para a comparação anterior de feedback direto com a ponte, continua disponível `python3 -I -B crates/bot/tests/legacy/measure.py "$bin/examples/legacy_feedback"`.
- [A troca na base](../../crates/bot/tests/legacy/help_update.py) usa o supervisor de `9ad1bd7b` para provar feedback e o cliente local para abrir ajuda no mesmo auxiliar depois da ativação. Repita com o caminho do `bot` da base no segundo argumento. O ciclo muda somente um comentário em `cogs/utility.py` e conserva o estado simulado da voz. Nesta versão, manifesto e `utility/commands/help.py` exigem reinício. As rotas e a prova de ajuda no Gateway pertencem ao trabalho de Atlas.

### Cruzamento com os commits de Atlas

O [ensaio separado](../../crates/bot/tests/legacy/help_atlas.py) monta o pacote acima no lugar do auxiliar de teste de Atlas. Mantém as asserções publicadas em [`68c4c8b3`](https://github.com/KyverKyvernitis/tts-bot/issues/26#issuecomment-8298051801). Exercita o par anônimo e o socket por caminho com atualização, reversão, reaplicação e rejeição da cópia com o ator alterado. Confere também o pacote de uma família em ambos. Em [`776af5f8`](https://github.com/KyverKyvernitis/tts-bot/issues/26#issuecomment-8298530686), `--composed` acrescenta os ensaios de diário e mixer com 0 e 4.200 feedbacks adicionais. Para incluir a medição sintética de 36 segundos use `--paced` no lugar de `--composed`.

```bash
for sha in 68c4c8b32ed751028c30fc87553123f7f693dd3b 776af5f802e4f3f68bcc3c4b84108bc97fbffd4b; do
  atlas="$lab/$sha"
  mkdir "$atlas"
  git archive "$sha" | tar -x -C "$atlas"
  for profile in debug release; do
    opt=()
    extra=()
    if [[ "$profile" == release ]]; then opt=(--release); fi
    if [[ "$sha" == 776af5f8* ]]; then extra=(--composed); fi
    (
      cd "$atlas"
      export CARGO_TARGET_DIR="$atlas/target"
      if (( ${#extra[@]} )); then sh crates/osaka-music/lab/worker.sh "$profile" build; fi
      cargo build --locked "${opt[@]}" -p guild-source --bin hybrid-gateway --example control_peer
    )
    python3 -I -B crates/bot/tests/legacy/help_atlas.py "$REF" "$atlas" "$atlas/target/$profile" "${extra[@]}"
  done
done
```

### Reversão

Encerre os processos de laboratório e descarte apenas as cópias temporárias. Para repetir o estado anterior, extraia `git archive 9ad1bd7b41b536faf60beef1df53174bdfb0c5d1` em outro diretório e compile ali. A versão anterior do pacote pode continuar com feedback sem declarar `utility`. Não troque o manifesto de uma versão ativa. O procedimento não publica comandos, não altera as cogs de origem e não é uma ativação de produção.
