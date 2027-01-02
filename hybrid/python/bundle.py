"""Monta um pacote isolado de laboratório a partir de uma referência local."""

import argparse
import json
from pathlib import Path
import shutil


# Lista fechada de fontes, inclusive imports transitivos. Nenhuma descoberta
# importando as cogs, cópia de configuração privada ou arquivo de execução.
FEEDBACK = (
    "cogs/__init__.py",
    "cogs/feedback/__init__.py",
    "cogs/feedback/cog.py",
    "cogs/feedback/components.py",
    "cogs/feedback/constants.py",
    "cogs/feedback/modals.py",
    "cogs/feedback/views.py",
)
UTILITY = (
    "config.py",
    "shared/help_catalog.json",
    "cogs/utility.py",
    "cogs/musica/__init__.py",
    "cogs/musica/integracoes/__init__.py",
    "cogs/musica/integracoes/ajuda.py",
    "cogs/tts/__init__.py",
    "cogs/tts/aliases.py",
    "cogs/tts/edge_endpoint.py",
    "cogs/tts/interface/__init__.py",
    "cogs/tts/interface/visoes_base.py",
    "cogs/tts/utils/__init__.py",
    "cogs/tts/utils/app_commands.py",
    "utility/__init__.py",
    "utility/base_archive.py",
    "utility/commands/__init__.py",
    "utility/commands/base.py",
    "utility/commands/help.py",
    "utility/commands/ping.py",
    "utility/commands/status.py",
    "utility/commands/ttsendpoint.py",
    "utility/commands/workers.py",
    "utility/commands/workers_registry.py",
    "utility/help_activity.py",
    "utility/help_center.py",
    "utility/interaction_safety.py",
    "utility/status/__init__.py",
    "utility/status/data.py",
    "utility/status/render.py",
    "utility/status/views.py",
    "utility/technical_commands.py",
)


def build(reference: Path, output: Path, *, utility: bool = True) -> None:
    reference = reference.resolve(strict=True)
    helper = Path(__file__).resolve().parent
    files = {name: reference / name for name in FEEDBACK}
    files["hybrid/python/feedback.py"] = helper / "feedback.py"
    modules = {"feedback": []}
    if utility:
        modules["utility"] = []
        files.update({name: reference / name for name in UTILITY})
        files["hybrid/python/help_service.py"] = helper / "help_service.py"

    for source in files.values():
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError(f"fonte inválida: {source.name}")
    output.mkdir(mode=0o700, parents=True)
    for name, source in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    (output / "modules.json").write_text(json.dumps({"modules": modules}), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True, help="raiz da cópia de referência")
    parser.add_argument("--output", type=Path, required=True, help="novo diretório do pacote")
    parser.add_argument("--feedback-only", action="store_true")
    args = parser.parse_args()
    build(args.reference, args.output, utility=not args.feedback_only)
