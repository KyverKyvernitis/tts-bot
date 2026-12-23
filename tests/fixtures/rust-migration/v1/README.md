# Contratos de comparação da migração Rust

A [decisão da coordenação](https://github.com/KyverKyvernitis/tts-bot/issues/26#issuecomment-7817078401) define os papéis e os critérios de aceite. Os dados são fictícios. Os comparadores funcionam fora de produção.

## Painel · 03D

Os [casos ordenados](../../../../crates/osaka-config/tests/fixtures/dashboard.json) alimentam o teste do modelo TypeScript e o teste da biblioteca Rust. Cada par em `entries` ocupa uma posição de `Object.entries` após a leitura do JSON. `prefix_unknown` antepõe chaves que o catálogo não reconhece. O campo `unchanged` significa que nenhuma gravação foi planejada. Salvar novamente o mesmo valor conta como gravação.

`delegate` exige que o serviço atual decida o lote inteiro, inclusive quando o restante da operação invalida a mudança de TTS. `mark_disabled` é a intenção de registrar a transição no novo contrato. Somente o escritor pode efetivá-la após verificar a revisão. O comparador não escolhe revisão, não autentica e não substitui o PATCH.

Na raiz do repositório, usar o toolchain fixado e as dependências do backend instaladas pelo lockfile.

```sh
cargo test --locked -p osaka-config
(cd dashboard/backend && node --import tsx --test tests/dashboard-rust-contract.test.ts)
```

## Dados, fila e reprodução · 03A a 03C

Recomeçar [cada caso](voice.json) a partir de uma cópia de `initial`. Aplicar `initial_overrides` por substituição no primeiro nível, inclusive campos nulos. O servidor de controle permanece intocado. `at_ms` é o tempo relativo do relógio simulado. `seq` resolve empates. O mesmo instante com ordem inversa muda o resultado de B.

- **03A** · `write` representa uma escrita confirmada. `observe` representa a leitura pelo consumidor, que pode pular revisões. Comparar a maior revisão coerente e os recibos por seção. Confirmar que a repetição do recibo perdido não aplica o corte duas vezes.
- **03B** · A já iniciou na maioria dos casos. B foi reservada antes de C. `prepared` indica síntese pronta. `try_first_frame` só pode iniciar uma fala válida. Uma reserva descartada não ganha a identidade de D pela assinatura repetida. `next` é a próxima fala elegível.
- **03C** · Contar um início somente no primeiro quadro consumido, incluindo um início já presente em `initial`. O vínculo novo não assume a reprodução antiga. Uma confirmação perdida exige reconciliação. `unknown` bloqueia repetição automática. O prazo em `delayed_play` é absoluto no relógio do caso.

Os campos de `expect` representam as garantias desejadas da respectiva frente. Não indicam que o legado já as cumpra. Registrar observações do legado, resultados do candidato e lacunas separadamente. Um leitor de JSON não comprova execução das filas, do banco ou do mixer.
