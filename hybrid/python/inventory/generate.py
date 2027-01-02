"""Inventário reproduzível do registro local de extensões para a #59."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from collect import REFERENCE, collect, stage
from surface import surfaces


# Leitura de domínio da revisão fixada, além dos indícios sintáticos. Cada
# entrada é obrigatória. Uma cog nova precisa de uma avaliação de estado.
STATE = {
    "antibot": "Armadilhas no SettingsDB, sessões e banimentos adiados. BotLocal consulta o bloqueio antes de encaminhar a mensagem.",
    "application_presence_admin": "Painel do proprietário sobre o ApplicationPresenceService do bot. O serviço mantém as opções e a rotação.",
    "birthday": "SettingsDB, datas, fuso, thread e mensagem do calendário por guilda. O ciclo diário e os bloqueios dependem do servidor.",
    "chatbot": "Coleção de conversas, memória, preferências e aprovações. Sessão HTTP, provedores de IA, voz e supervisor de tarefas.",
    "color_roles": "Configuração e mensagens públicas no SettingsDB. Recompõe seletores por mensagem, paletas e emojis da aplicação.",
    "dashboard_sync": "Consulta revisões no SettingsDB e recarrega o cache. Chama dinamicamente BirthdayCog, FormsCog, TicketsCog, ColorRolesCog e TTSVoice.",
    "feedback": "Coleções de protocolos e contadores, fórum, threads e mensagens diretas. Restaura os controles de tópicos abertos.",
    "forms": "Configuração, respostas, revisão e mensagens publicadas. Bloqueios por guilda e restauração de formulários e análises.",
    "games": "Economia, fichas, partidas e efeitos no banco. Caches de perfil e classificação, recuperação de Buckshot, áudio e sessões.",
    "musica": "AudioRouter, histórico, fila, arquivo e conexões com o worker. O coordenador de arquivo é iniciado pelo setup.",
    "role_cooldown": "Menção de cargo configurado. Restaura períodos de espera do SettingsDB e mantém temporizadores por guilda.",
    "role_icons": "Vínculos no SettingsDB, ícones originais e renderizados em disco. Cor do membro, bloqueios e atualização adiada.",
    "say": "Webhook temporário, autor, canal, prazo e anexos da sessão em memória. Verifica permissões e remove o webhook.",
    "self_roles": "SettingsDB separa rascunhos de publicações. Bloqueio por membro e guilda, restauração dos cartões por ID da mensagem e atualização dos posts publicados.",
    "terminal_cmd": "Execução privilegiada, arquivos e subprocessos. Também mantém anúncios e sincronização com recuperação de operações em SQLite.",
    "tickets": "Configuração e canais no SettingsDB. Restaura painel público e ações de cada ticket pelas mensagens gravadas.",
    "utility": "Caches de prefixos, permissões e IDs, cartões com prazo e atividade recente. Também há painel de status, workers e configuração de endpoints.",
    "welcome": "Configuração por guilda, convites, regras e variantes para canal, DM e webhook. Caches de cores e tarefas de convites e limpeza de emojis.",
    "tts.cog": "SettingsDB, perfis, prefixos, sessões e filas de voz. Deduplicação, cache de vozes, catálogo de CDs, recuperação e telemetria.",
    "tts.toggle": "Entrada delegada a TTSVoice. Usa a guilda, permissões e o estado do painel de opções da outra extensão.",
}


def inventory(reference):
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="osaka-inventory-") as temp:
        root = Path(temp).resolve()
        files = stage(reference, root)
        try:
            registry, controls = collect(root)
            evidence = surfaces(root, files, registry)
        finally:
            os.chdir(cwd)
    for key, row in registry.items():
        row["state"] = STATE[key.removeprefix("cogs.")]
        row.update(evidence[key])
    return dict(reference=REFERENCE, extensions=registry, controls=controls)


def code(items):
    return ", ".join(f"`{name}`" for name in items) or "∅"


def render(report):
    rows = report["extensions"]
    count = {key: sum(len(item[key]) for item in rows.values())
             for key in ("prefix", "groups", "slash", "listeners")}
    aliases = sum(len(cmd["aliases"]) for row in rows.values() for cmd in row["prefix"].values())
    controls = report["controls"]
    lines = [
        "# Inventário das extensões Python do Osaka",
        "",
        f"Referência `{report['reference']}`. Relatório gerado por `generate.py`.",
        "",
        f"O registro local produziu **{len(rows)} cogs**, {count['prefix']} comandos por prefixo "
        f"com {aliases} aliases, {count['slash']} comandos slash, {count['groups']} grupos slash "
        f"e {count['listeners']} listeners. Os listeners são contados por método.",
        "",
        f"Há também {len(controls)} controles tratados em mensagens, com "
        f"{sum(map(len, controls.values()))} grafias. Cada uma passou pelo analisador com `_` e `🎵`.",
        "",
        "O [método, os limites e as diferenças de versão](README.md) explicam o que foi exercitado. "
        "As rotas sem prova específica continuam pendentes, incluindo todos os comandos de prefixo "
        "registrados pelo discord.py. Os dois comandos de mensagem da Utility passam por listeners.",
        "",
        "## Cobertura das entradas de mensagem",
        "",
        "| Controle | Grafias depois do prefixo | Cobertura desta etapa |",
        "|---|---|---|",
    ]
    coverage = {"ping": "Rust, inclusive painel", "clear": "Rust, limpeza da fila no replay",
                "help": "Ponte, abertura do cartão", "panel_user": "Pendente, só há despacho parcial de p em Rust"}
    for key, names in controls.items():
        lines.append(f"| `{key}` | {code(names)} | {coverage.get(key, 'Pendente')} |")
    lines.extend(["", "## Comandos, listeners e indícios por extensão", "",
                  "No slash, apenas `/ping` tem painel nativo e `/help` abre pela ponte. "
                  "Em feedback, só a solicitação de confirmação do botão Resolver atravessa a ponte. "
                  "O comando `/feedback` e a confirmação definitiva seguem pendentes.",
                  "", "As localizações indicam o caminho e a linha do código Python fixado. "
                  "O símbolo ∅ indica ausência pelo método descrito.",
                  ""])
    for index, (extension, row) in enumerate(rows.items(), 1):
        prefix = []
        for name, cmd in sorted(row["prefix"].items()):
            entry = code([name] + cmd["aliases"])
            prefix.append(entry + (" (oculto)" if cmd["hidden"] else ""))
        slash = ["/" + item["name"] + (" (guilda)" if item["guild"] else "") for item in row["slash"]]
        lines.extend([
            f"### {index}. `{extension}` · {row['name']}",
            "",
            f"`{row['origin']}`. {row['state']}",
            "",
            f"- **Prefixo e aliases** — {' · '.join(prefix) or '∅'}",
            f"- **Slash** — {code(sorted(slash))}",
            f"- **Grupos** — {code('/' + name for name in sorted(row['groups']))}",
            f"- **Listeners** — {code(row['listeners'])}",
            f"- **Imports absolutos fora da biblioteca padrão** — {code(row['imports'])}",
            f"- **Consultas literais a cogs** — {code(row['lookups'])}",
            f"- **Construção direta e decoradores de UI** — {code(row['inline'])}",
            f"- **Chamadas a add_view** — {code(row['views'])}",
            f"- **Ciclos de tasks.loop** — {code(row['loops'])}",
        ])
        if row.get("subcommands"):
            commands = [code([name] + list(aliases)) for name, aliases in row["subcommands"].items()]
            lines.append(f"- **Subcomandos internos de cmd e aliases** — {' · '.join(commands)}")
        if row.get("triggers"):
            lines.append(f"- **Gatilhos sem prefixo** — {code(row['triggers'])}")
        for key, title in (("ui", "Classes de interface"), ("ids", "Expressões custom_id"),
                           ("tasks", "Agendamentos")):
            sites = row[key]
            if not sites:
                continue
            lines.append(f"- **{title}**")
            for file, names in sites.items():
                lines.append(f"  - `{file}` — {code(names)}")
        lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True, help="raiz do arquivo Git de c8a18255")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="confere o relatório versionado")
    mode.add_argument("--json", action="store_true", help="imprime também as origens de cada comando")
    args = parser.parse_args()
    report = inventory(args.reference)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    output = HERE / "INVENTARIO.md"
    contents = render(report).encode()
    if args.check:
        if contents != output.read_bytes():
            raise SystemExit("O inventário versionado diverge da referência")
        print(f"Inventário conferido em {REFERENCE}")
    else:
        output.write_bytes(contents)


if __name__ == "__main__":
    main()
