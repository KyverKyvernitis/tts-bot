# Verificação de retorno do TTS nativo

`osaka-release` lê dois pacotes locais de [build-tts-native.py](../../scripts/build-tts-native.py). Se houver uma cópia inativa da instalação, também verifica os dois conjuntos nela. A ferramenta não executa os binários, baixa arquivos, altera links ou corrige o estado do serviço.

## Uso em laboratório

A partir da raiz do workspace, em um ambiente com a toolchain do projeto, execute os testes. Os testes usam pastas descartáveis e cabeçalhos ELF sintéticos.

```sh
cargo test --locked -p osaka-release
```

Para conferir pacotes reais, use os diretórios que contêm `manifest.json` e os executáveis. Obtenha os dois SHA-256 dos manifestos originais por um canal de build confiável e independente das cópias examinadas. A versão pode coincidir entre builds. Os conteúdos dos dois conjuntos devem ser diferentes para demonstrar a troca.

```sh
cargo run --locked -q -p osaka-release -- "$ALVO" "$B" "$SHA_B" "$A" "$SHA_A"
cargo run --locked -q -p osaka-release -- "$ALVO" "$B" "$SHA_B" "$A" "$SHA_A" "$COPIA_AB"
cargo run --locked -q -p osaka-release -- "$ALVO" "$A" "$SHA_A" "$B" "$SHA_B" "$COPIA_BA"
```

O primeiro comando compara os pacotes. O segundo espera B selecionada e A de reserva. O terceiro verifica uma cópia obtida após o retorno a A, com B de reserva. O ensaio de instalação e a captura das cópias são externos à ferramenta. Use entradas estáveis, com acesso de escrita restrito e sem instalador concorrente. Preserve os links relativos ao copiar. Evite caminhos com links ou `..`.

## Evidências

- O perfil local aceita `tts-native-artifact-v1` com `file` igual a `name`, sem URLs ou campos extras. Exige `tts-worker` nos dois conjuntos. Aceita também `tts-worldline-native` nos dois conjuntos GNU. Limites de 256 KiB por JSON, 128 MiB por arquivo e dois arquivos por conjunto. A leitura dos executáveis usa blocos de 64 KiB.
- O hash fornecido cobre os bytes originais de cada manifesto. O identificador de release usa JSON compacto com chaves ordenadas como no [instalador](../../scripts/install-tts-native.py). A cópia instalada pode ter formatação diferente. Os dois links devem selecionar os identificadores esperados. Os manifestos instalados e os hashes dos binários são verificados novamente.
- Um diário presente impede aceitar a cópia. Sem diário, ainda é obrigatório conferir a seleção com `status.json`. Se uma queda ocorrer entre a remoção do diário e a gravação do status, `status_mismatch` indica divergência. Preserve a cópia para diagnóstico. O verificador não decide qual operação repetir.
- Saída 0 indica concordância dos itens examinados. Saída 1 indica falha de leitura ou de verificação. Saída 2 indica uso inválido. Sem a cópia, `snapshot_verified` é falso e `restart_required` fica nulo. Com a cópia, o reinício informado é o registrado pelo instalador. `running_process_verified` permanece falso em todos os casos.

## Limites

Os alvos são `x86_64-unknown-linux-gnu`, `aarch64-unknown-linux-gnu` e `aarch64-linux-android`. Os dois últimos têm a mesma arquitetura ELF. Conferir o alvo declarado e o cabeçalho não demonstra compatibilidade com Bionic, glibc ou bibliotecas de voz. A próxima prova exige verificar no ambiente de destino a versão e o hash do processo supervisionado, a síntese funcional e a continuidade da sessão. O lote 02 depende dessas evidências.
