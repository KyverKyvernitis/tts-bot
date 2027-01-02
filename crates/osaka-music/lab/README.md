# Worker de áudio em processo separado

Continuação da [#58](https://github.com/KyverKyvernitis/tts-bot/issues/58) sobre `9ad1bd7b`. O processo de laboratório recebe comandos no stdin. Cada par de bot e guilda tem uma saída estéreo local, um `Worker` e uma `VoiceSession`. O controlador não recebe PCM. O experimento usa os sinais de [hybrid.rs](../tests/mixer/hybrid.rs), sem credenciais, rede, dispositivo de áudio ou reprodução externa.

## Iniciar

Na raiz do repositório, com o Rust fixado no workspace e as dependências no cache, crie um diretório privado **uma única vez por laboratório**. Guarde o caminho para a recuperação. O script compila as bibliotecas com Cargo e liga o binário com rustc, como em [hybrid.sh](../tests/mixer/hybrid.sh). Isso evita uma dependência circular entre o adaptador de voz e o mixer.

```sh
sh crates/osaka-music/lab/worker.sh release build
state=$(mktemp -d)
"${CARGO_TARGET_DIR:-target}/release/mixer-worker" --state "$state" --bot 41 --guild 42 --worker w1 --generation 7
```

Mantenha os dois pipes abertos. Envie uma linha e leia a resposta antes do próximo pedido. O processo usa o tempo monotônico decorrido desde a inicialização, em ms. O controlador deve considerar o tempo de trânsito no orçamento original do pedido. Uma linha atrasada não ganha um novo prazo. O fim do stdin encerra o processo. A saída de diagnóstico vai para stderr.

- Os valores padrão são bot 41, worker `w1` e guilda 42. Para duas guildas, use `--guild 42 --guild 43`. O supervisor escolhe a origem no início. Nenhum pacote abre uma sessão por conta própria.
- `--state DIR` e `--generation N` são obrigatórios. A geração é positiva e deve aumentar a cada novo processo para o mesmo par de bot e guilda. A trava exclusiva dura até a saída do processo.
- A faixa sintética é contínua até um controle de música. Cada faixa tem posição e token próprios. A fila admite quatro faixas em espera. `--duck 0.25` reduz o ganho alvo a um quarto durante a fala. O padrão 1 facilita a verificação independente de cada amostra.
- A fala de laboratório tem uma única parte, motor `test`, formato `pcm` e 1.800 quadros. A política inicial usa o painel habilitado na revisão 7. O token de reserva começa em 2. Os metadados não escolhem um arquivo, endereço remoto ou executável. A sessão do User 2 admite a fala, controla o leitor e só expõe PCM no callback autorizado de `consume`.
- `--capture DIR` cria os arquivos locais `41-42.pcm` e `41-42.jsonl` para essa guilda, recusando sobrescrita. Sem essa opção o worker mistura e descarta a saída. Cada quadro emitido contém 960 pares L/R s16le a 48 kHz, 3.840 bytes. O JSONL anota o instante após a escrita do PCM, o instante previsto, a presença de fala e o número de faixas em espera. As capturas crescem com a duração.
- No modo normal o primeiro quadro vence em 20 ms. `--start-ms N` agenda o primeiro callback em outro múltiplo positivo de 20 ms. `--limit N` interrompe os callbacks após N períodos ativos, mantendo o controle aberto. São opções para delimitar a medição.
- `--manual` é exclusivo para traços determinísticos. Um pedido validado da origem avança o relógio por `sent_ms`, com salto máximo de 90 s. Ao consultar em 12.000 ms, por exemplo, já houve 600 callbacks no calendário padrão. Nesse modo o ensaio aguarda o leitor. No modo real, antes do callback, o processo dá ao leitor sintético até 4 ms de preparação compartilhados entre todas as guildas. Depois desse orçamento, se a fala ainda estiver pendente, a música avança normalmente. O callback não espera pela leitura.

## Controle e prova

Use [`Request::send_at`](../src/worker/control.rs). O transporte grava exatamente os bytes de `encode_at` seguidos de LF e devolve os bytes da resposta sem o LF. São até 65.536 bytes de JSON por direção. O hash cobre o pedido original sem LF. Uma linha acima do limite é descartada até o próximo LF. Um objeto sem LF no fim do pipe é inválido. Um erro de enquadramento sem correlação nunca prova o resultado de um comando.

O [primeiro vetor da #57](https://github.com/KyverKyvernitis/tts-bot/issues/57#issuecomment-8291454019) é verificado por [process_pipe.rs](../tests/mixer/process_pipe.rs). `status=pending` e `fresh=true` registram a intenção. Para esclarecer uma resposta perdida, consulte `Operation::Query` com um comando próprio, o mesmo pedido e o ID original em `target_command_id`. Confira bot, guilda, worker, geração, pedido, comando e hash. A contagem de quadros cresce somente após consumo. Uma confirmação do controle de limpeza não equivale ao terminal da fala.

Nos [cinco pedidos do User 2](https://github.com/KyverKyvernitis/tts-bot/issues/58#issuecomment-8291510407), o procedimento de referência posterga a prova final entre as consultas de 60 e 80 ms. No processo com `--manual --start-ms 80`, a reserva cancelada antes da primeira amostra já fornece prova de zero quadros na consulta de 60 ms. O recibo informa `cancelled` e `first_frame_observed=false`. Com início em 20 ms, o corte em 40 ms vem após dois quadros. Compare os efeitos de acordo com a ordem de consumo de cada execução.

O [caso de perda do histórico do núcleo](https://github.com/KyverKyvernitis/tts-bot/issues/58#issuecomment-8297959685) exige um cuidado adicional. Troque o transporte preservando a instância do cliente e a intenção original. Outro texto sob os mesmos IDs recebe `conflict`. Se a negativa se perder, o hash de uma consulta identifica a consulta e o recibo continua vinculado ao pedido anterior. Sem o histórico, bloqueie a retomada até recuperar a intenção original ou resolver a origem e iniciar outra geração.

## Falha e reversão

1. Com os pipes vivos, silêncio ou perda de resposta não recriam o leitor. As threads de entrada e saída usam filas limitadas a quatro mensagens cada e o loop guarda no máximo uma resposta pendente. Se o cliente não liberar espaço durante 3 s de saturação contínua, o filho encerra com erro. Com o EOF conhecido, a drenagem tem limite de 1 s. O supervisor deve aguardar o processo e considerar incertas as respostas ausentes.
2. Após uma morte, **não deduza a posição nem o término pelo status da nova origem**. O arquivo por bot e guilda registra gerações e IDs de fala antes de abrir o leitor. Não contém PCM ou texto de síntese. O sucessor exige o mesmo diretório, a saída da origem anterior e geração maior. Um ID já registrado devolve `uncertain` mesmo com outro comando. Só uma fala independente pode começar. Um registro truncado impede a abertura.
3. Para reverter, suspenda novas admissões, consulte a origem, espere o término ou uma interrupção comprovada e encerre o filho. No controlador anterior preserve a lista dos pedidos já entregues ou incertos. Só restaure uma faixa a partir de token e posição comprovados. Sem prova, mantenha o pedido bloqueado. A cópia de `9ad1bd7b` continua disponível para repetir os ensaios em memória.

A sessão mantém os recibos completos em memória. O arquivo bloqueia repetição após reinício, sem restaurar recibos, filas ou PCM. O laboratório não compacta o histórico de IDs. Apagar o diretório remove a proteção. A sincronização do registro e as capturas usam disco local e podem afetar a latência. Não há garantia de prazo em tempo real.

## Reproduzir

```sh
for profile in debug release; do
  sh crates/osaka-music/lab/worker.sh "$profile" test
  OSAKA_PACED=1 sh crates/osaka-music/lab/worker.sh "$profile" output
done
```

O modo `test` executa os testes unitários do binário, os [vetores](../tests/mixer/process_pipe.rs), as [falhas de transporte e reinício](../tests/mixer/process_recovery.rs) e a [comparação de PCM](../tests/mixer/process_output.rs). A verificação contínua inclui os cortes em 0, 12, 30 e 34 s e o fim aos 36 s. Há traços adicionais para fila, histórico, pausa, ganho, restauração e o instante de fim da fala.

O ensaio cadenciado usa 400 ms de preparação e 1.800 callbacks. Mede os intervalos e o atraso até a escrita de cada quadro. A contagem de atrasos usa o limite de 20 ms após o instante previsto. Em Linux com procfs e `getconf`, a CPU acumulada e o RSS são do filho, incluindo suas threads. A janela de observação inclui a preparação e a consulta final. Esses números não medem a entrega ao Discord nem a memória conjunta de uma VPS.
