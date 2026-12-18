# Amostra de memória

`osaka-ops` lê uma amostra local, imprime uma linha JSON e encerra. Não altera limites, inicia serviços ou envia dados. Os argumentos opcionais `--guilds` e `--active-voice` registram o total de servidores e quantos deles têm voz ativa, conforme informado pelo operador. Omita o que for desconhecido para obter `null`. Zero indica uma contagem conhecida.

## Teste sintético no Termux

Execute na raiz do workspace com a ferramenta integrada. O exemplo usa somente a amostra incluída e dispensa acesso a `/proc`.

```sh
cargo test --locked -p osaka-ops
cargo run --locked --quiet -p osaka-ops -- --guilds 100 --active-voice 4 --meminfo crates/osaka-ops/fixtures/meminfo.txt
```

O resultado esperado contém `host.mem_total_bytes` de 1.073.741.824, `mem_available_bytes` de 268.435.456 e `swap_used_bytes` de 134.217.728. O campo `cgroup_v2` fica nulo e `warnings` fica vazio. Os quatro servidores com voz são hipotéticos.

## Interpretação no Linux

Sem `--meminfo`, o binário lê `/proc/meminfo`. O grupo `host` usa `MemTotal`, `MemAvailable`, `SwapTotal` e `SwapFree`, convertendo kB do kernel em bytes. `MemFree` não substitui `MemAvailable`. O uso de swap é a diferença entre total e livre.

Use `--cgroup DIRETÓRIO` somente com o diretório cgroup v2 do serviço. Os campos `memory.current`, `memory.peak`, `memory.max`, `memory.swap.current` e `memory.swap.max` ficam em bytes. A string `"max"` indica limite ilimitado nesse nível. Os campos de `memory.events` são contagens acumuladas. Compare duas amostras do mesmo grupo para perceber novos eventos.

Não some o uso do grupo aos totais do host ou ao RSS. A amostra não estima capacidade por servidor. As leituras são sucessivas e podem refletir instantes diferentes.

O formato `osaka-memory-v1` usa `null` e códigos em `warnings` para dados ausentes ou inválidos. Caminhos e conteúdo bruto ficam fora da saída. O código de saída é 0 para amostra válida, 1 para memória do host incompleta ou `memory.current` solicitado indisponível e 2 para argumentos inválidos. Campos opcionais do grupo podem gerar avisos com saída 0.

## Comparação antes e depois

Use a mesma carga sintética e o mesmo limite de memória para o legado e o candidato. Registre fora do processo amostrado o commit, a fase e o horário de cada leitura. Mantenha a música no worker.

| Fase | O que registrar |
|---|---|
| Repouso | 100 servidores cadastrados, nenhum com voz ativa, perfis e caches já carregados |
| Rajada | Servidores com voz simultânea, profundidade das filas, tempo até a primeira fala e mínimo de memória disponível |
| Saturação | Pico do grupo, variação de swap e de eventos de falta de memória, atrasos e descartes |
| Drenagem | Filas vazias, memória retida após o mesmo intervalo de espera e evolução entre ciclos |

Um pico pode anteceder o ensaio. Use um grupo novo por execução no laboratório e compare contadores do início ao fim dentro de cada grupo. Para atribuir um pico a uma fase, use um ensaio dedicado. Leituras do celular descrevem o celular. A capacidade da VPS exige medições em Linux x86-64 com orçamento equivalente.
