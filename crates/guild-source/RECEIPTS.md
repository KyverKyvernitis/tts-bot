# Operação contínua do Gateway em laboratório

Continuação da #56 sobre `9ad1bd7b`. O [roteiro original](HYBRID.md) e
`bot --replay` mantêm o teto de 4.096 eventos e comandos. Para atravessar
esse teto e recuperar o histórico do núcleo, use um diretório local
exclusivo e estável por bot, em disco confiável. O exemplo usa uma cópia
descartável. Cada invocação reabre o mesmo histórico.

```sh
DIR=$(mktemp -d)
BIN="${CARGO_TARGET_DIR:-target}/debug"
for rodada in 1 2; do
  "$BIN/hybrid-gateway" --fixture --receipts "$DIR" --scripted \
    < crates/guild-source/lab/hybrid.ndjson
done
```

Na primeira passagem o pedido de feedback fica sem resposta. Na segunda,
o clique recebe `uncertain` e os pings recebem `duplicate`. A ordem de
saída entre guildas ou recusas pode variar. Coloque `--receipts DIR`
após `--fixture` ou `--port PORTA` e antes de `--scripted`,
`--supervised` ou `--supervised-pair`. A fonte sintética atende as
guildas 1 e 2 no replay finito e de 1 a 100 na carga contínua. Com
`--port`, só a consulta local ao MongoDB fornece configurações.

## API e ciclo de uma decisão

1. Abra `Hybrid::with_receipts(pool, bot, clock, dir)` antes de iniciar o
   heartbeat. Um único dono conserva a instância em reconexões e trocas de
   cog. Recrie as autoridades do cache após reinício. Na invalidação sem
   retomada, chame `invalidate_access()`. Um evento nunca concede acesso.
2. Passe o prazo absoluto em `submit` e consulte `poll` sem esperar.
   A reserva captura o contexto ou a recusa naquele instante. Novo prazo,
   permissão ou sequência de retomada não reabre o mesmo ID. Uma troca do
   contexto invalida até uma autorização idêntica em trânsito.
3. O núcleo aguarda o ACK de `Pending` antes de enviar o trabalho ao pool
   ou liberar uma decisão. Revalida prazo e autoridade. O diário recebe
   `Done` quando o núcleo consome a decisão, inclusive recusas. Um pedido
   de feedback continua reservado até `finish_feedback`, abandono, descarte
   por prazo ou invalidação. Passe o ID esperado separado da linha da cog.
4. Na parada, cesse a entrada, termine as chamadas do auxiliar, drene
   `pending()` com `poll()` e use `close()` fora do laço. O encerramento
   verifica a gravação final. Pedidos sem conclusão durável tornam-se
   incertos na próxima abertura. Não reproduza um efeito por falta de resposta.

Para outros consumidores, ative `Replay::enable_long_running()` uma vez por
sessão de comandos. A ativação é idempotente. Esse histórico local é
volátil. A proteção entre processos vem do Gateway. Para a ponte e o
supervisor, use uma `bot::receipts::Window<V>` por domínio de IDs únicos.
Reserve com `admit(id, value, now_ms)` antes do efeito. Compare os dados
originais em `get(id)` se receber `Reject::Retained`. Use `complete` apenas
no fim, com tempo monotônico. `check` só consulta. Para reconstruir a janela,
guarde `floor()` junto de `records()` e passe ambos a `Window::restore`.
Um consumidor precisa definir sua própria confirmação e recuperação.
Esta etapa não muda o runtime, as operações do supervisor nem a ponte.

## Retenção, sobrecarga e falhas

Cada janela aceita até 4.096 IDs. O prazo lógico de comparação é de
900.000 ms após a primeira conclusão. A pressão pode encurtá-lo. Pendentes
permanecem protegidos mesmo abaixo do piso. Cada admissão pode retirar um
único concluído, o de menor ID, por idade ou capacidade. O piso registra o
maior retirado. Um máximo isolado não impede a passagem de IDs menores.
Uma entrada vencida pode conservar seu resumo até a substituição individual.

| Resposta | Significado e conduta |
| --- | --- |
| `duplicate` | Mesmo ID e resumo retidos, inclusive recusas e operações em andamento. Sem nova ação. |
| `conflict` | ID retido com resumo diferente. Sem ação. |
| `stale` | Comparação vencida ou ID fora do intervalo seguro. Inclui IDs inéditos muito atrasados. |
| `uncertain` | Admissão anterior sem conclusão durável. Verificar externamente, sem repetição automática. |
| `busy` | Fila de trabalho cheia. A recusa do evento consome o ID. Uma reconfirmação também pode aguardar nova tentativa para não ultrapassar uma admissão da mesma guilda. |
| `receipt_busy` | Não houve admissão do novo ID nem ação. Drenar as confirmações antes de tentar admitir novamente. |
| `invalid_receipts`, `receipt_failure` | Abertura recusada ou gravador indisponível. Parar e verificar os arquivos. Não recriar automaticamente. |

Só o trabalho pendente carrega a entrada necessária à decisão. O diário
contém ID, resumo de 64 bits, instante, estado e metadados de recuperação.
O resumo inclui bot, tipo e JSON de campos ordenados, sem sequência.
O ID impede uma segunda execução mesmo se os resumos colidirem. O resumo
e a soma FNV-1a detectam diferenças acidentais, sem autenticação ou garantia
de sigilo. Proteja o diretório. Os instantes usam o relógio monotônico desde
a abertura, ancorado no maior valor entre tempo Unix e último instante
recuperado. Alterar o relógio entre processos pode mudar a duração útil
da comparação. Autorizações e prazos de pedidos não são restaurados.

O núcleo limita a 128 as admissões, trabalhos, chamadas de feedback e
conclusões ainda sem ACK, em conjunto. Mantém os limites de 64 trabalhos
e 16 pedidos de feedback. A fila do gravador comporta 256 operações, com
lotes de até 64 e `sync_all`. Outra thread prepara uma imagem ao atingir
4.096 operações. Até 1.024 operações podem continuar no diário vigente
antes de instalar a cópia com o sufixo, por troca atômica e sincronização
do diretório. Um disco parado pode atrasar novas admissões de qualquer
guilda e saturar a fila. O laço de recepção e os trabalhadores não esperam
por I/O do diário. Abertura e fechamento podem esperar.

O par `receipts.lock` e `receipts.wal` é obrigatório após a inicialização.
O temporário `receipts.next` nunca substitui um WAL inválido na abertura.
A trava impede dois donos. Uma gravação interrompida que deixe o WAL
inconsistente exige intervenção. Um diretório ausente ou vazio significa
primeiro uso. A proteção depende de preservar o histórico íntegro mais
recente. Não cobre perda total, restauração de imagem antiga, alteração
deliberada, eleição entre máquinas ou confirmação externa no Discord.
Uma queda após a ação local pode deixar `Pending` ou `Done`. Ambos impedem
nova execução. `Done` não comprova entrega ao destinatário.

## Reproduzir e reverter

Use Linux com Python 3.11 ou superior. Para os testes integrados, use o
ambiente Python do supervisor com psutil e as dependências da cog,
Node 24, dependências de dashboard/backend e `OSAKA_TEST_MONGOD` apontando
para o mongod descartável, como em [HYBRID.md](HYBRID.md).

```sh
cargo clippy --locked -p bot -p guild-source --all-targets -- -D warnings
for perfil in debug release; do
  opt=""
  if [ "$perfil" = release ]; then opt=--release; fi
  BIN="${CARGO_TARGET_DIR:-target}/$perfil"
  cargo build --locked $opt -p bot -p guild-source --bins
  cargo test --locked $opt -p bot -p guild-source --no-fail-fast
  python3 -I -B crates/guild-source/lab/receipts.py "$BIN" --finite
  python3 -I -B crates/guild-source/lab/receipts.py "$BIN"
  python3 -I -B crates/guild-source/lab/supervised.py "$BIN/hybrid-gateway"
  python3 -I -B crates/guild-source/lab/continuous.py "$BIN/hybrid-gateway" --mongo
done
```

O controle `--finite` também aceita o diretório dos binários da base limpa.
O ensaio de pressão mede 20 mil pings em 100 guildas e 20 mil em uma,
com rajadas de até 32. Conta da escrita no pipe até cada linha lida pelo
controlador, incluindo o tempo na fila. Os percentis são por posição na
amostra ordenada e o pico é VmHWM do processo Rust. As sondas de borda,
perda de saída e interrupção do filho ficam fora dos percentis. O teste
integrado preserva os controladores originais e acrescenta a opção ao
executável com diretórios temporários distintos. O modo supervisionado
padrão do teste usa o par Unix anônimo.

Para reverter o laboratório, pare a entrada, drene e feche o núcleo,
preserve o diretório da experiência e inicie outro roteiro finito sem
`--receipts` ou em uma cópia de `9ad1bd7b`. Nunca reenvie eventos reais
a uma sessão sem o histórico. Não há migração do banco ou do Cargo.lock.
