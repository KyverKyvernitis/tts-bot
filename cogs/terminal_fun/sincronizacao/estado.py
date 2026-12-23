from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path


class Aviso(Exception):
    """Explicação curta que pode ser exibida no painel."""


class VinculoAlterado(Aviso):
    """Interrompe o lote se a gravação perdeu a versão esperada."""


@dataclass
class Item:
    tipo: str
    dados: dict
    canal: int | None = None
    posicao: int = 0
    gerido: str = ""
    animado: bool = False
    # O inventário conserva todas as exceções para a prévia e o backup.
    locais: list = field(default_factory=list)
    de_assinante: bool = False
    # Os IDs das etiquetas são locais ao fórum. Não entram na comparação.
    etiquetas: list = field(default_factory=list)
    # Identidade do bot dono do cargo, usada apenas para comparar posições.
    bot_id: str | None = None

    @property
    def nome(self) -> str:
        return self.dados["name"]

    @property
    def cargos_locais(self) -> list:
        """Cargos gerenciados pelo Discord que não têm par no outro servidor."""
        return [r for r in self.locais if r["type"] == 0]

    @property
    def individuais(self) -> int:
        return sum(r["type"] == 1 for r in self.locais)


@dataclass
class Servidor:
    id: str
    itens: dict[str, Item]
    recursos: set[str] = field(default_factory=set)
    protegidos: set[str] = field(default_factory=set)
    permissoes: int = 0
    hierarquia: tuple[int, int] = (0, 0)
    ausencias: set[str] = field(default_factory=set)
    limite_emojis: int | None = None
    limite_sons: int | None = None
    limite_bitrate: int = 96000
    foruns_incompletos: set[str] = field(default_factory=set)
    onboarding: dict | None = None
    erro_onboarding: str = ""
    cargos_bot: set[str] = field(default_factory=set)
    canais_incompletos: bool = False
    # O dono mantém acesso independentemente dos cargos.
    admin_autor: set[str] = field(default_factory=set)

    @property
    def nome(self):
        return self.itens["perfil"].nome


@dataclass
class Vinculo:
    a: str
    b: str
    pares: dict[str, str]
    bases: dict[str, dict[str, dict]]
    pendentes: dict[str, str] = field(default_factory=dict)
    codigo: str = field(default_factory=lambda: uuid.uuid4().hex)
    versao: int = 0
    onboarding: dict = field(default_factory=dict)

    def outro(self, origem: str) -> str:
        if origem not in (self.a, self.b):
            raise Aviso("Esse vínculo mudou. Abra o painel de novo.")
        return self.b if origem == self.a else self.a

    def mapa(self, origem: str) -> dict[str, str]:
        return dict(self.pares) if origem == self.a else {v: k for k, v in self.pares.items()}

    def associar(self, origem: str, chave: str, alvo: str) -> None:
        esquerda, direita = (chave, alvo) if origem == self.a else (alvo, chave)
        self.pares[esquerda] = direita
        self.pendentes.pop(chave, None)

    def separar(self, origem: str, chave: str, alvo: str) -> None:
        self.pares.pop(chave if origem == self.a else alvo, None)
        self.bases[origem].pop(chave, None)
        self.bases[self.outro(origem)].pop(alvo, None)
        self.pendentes.pop(chave, None)


class Banco:
    def __init__(self, caminho: Path):
        self.caminho = caminho

    @contextmanager
    def reservar(self, codigo):
        # Uma extensão antiga pode continuar concluindo um push após o reload.
        # O kernel solta a reserva também em caso de encerramento abrupto da VPS.
        if os.name != "posix":
            yield
            return
        import fcntl

        with self.caminho.with_name(f"{codigo}.lock").open("a") as trava:
            try:
                fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Aviso("Já existe uma operação entre esses servidores.") from None
            yield

    @contextmanager
    def _conexao(self):
        self.caminho.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.caminho)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("""CREATE TABLE IF NOT EXISTS vinculos (
                codigo TEXT PRIMARY KEY, a TEXT NOT NULL, b TEXT NOT NULL,
                versao INTEGER NOT NULL, dados TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS historico (
                codigo TEXT REFERENCES vinculos(codigo) ON DELETE CASCADE,
                lote TEXT, autor TEXT, destino TEXT, acao TEXT, item TEXT,
                antes TEXT, depois TEXT, instante INTEGER DEFAULT (strftime('%s', 'now')))""")
            db.execute("""CREATE TABLE IF NOT EXISTS execucoes (
                codigo TEXT PRIMARY KEY REFERENCES vinculos(codigo) ON DELETE CASCADE,
                lote TEXT NOT NULL, dados TEXT NOT NULL, cancelado INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS limites (
                destino TEXT, fila TEXT, ate REAL NOT NULL, PRIMARY KEY(destino, fila))""")
            db.execute("""CREATE TABLE IF NOT EXISTS backups_permissoes (
                codigo TEXT NOT NULL REFERENCES vinculos(codigo) ON DELETE CASCADE,
                servidor TEXT NOT NULL, lote TEXT PRIMARY KEY, autor TEXT NOT NULL,
                instante INTEGER NOT NULL, acao TEXT NOT NULL, dados TEXT NOT NULL,
                sha256 TEXT NOT NULL)""")
            yield db

    @staticmethod
    def _json(vinculo):
        return json.dumps(
            {
                "pares": vinculo.pares,
                "bases": vinculo.bases,
                "pendentes": vinculo.pendentes,
                "onboarding": vinculo.onboarding,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def carregar(self, servidor: str) -> Vinculo | None:
        with self._conexao() as db:
            linha = db.execute(
                "SELECT codigo,a,b,versao,dados FROM vinculos WHERE a=? OR b=?", (servidor, servidor)
            ).fetchone()
        if linha:
            codigo, a, b, versao, dados = linha
            campos = json.loads(dados)
            # A v10 guardava a escolha da tela por destino. Uma execução já
            # aprovada tem sua própria cópia em Lote e continua no mesmo modo.
            campos.pop("destinos_estrutura", None)
            return Vinculo(a, b, codigo=codigo, versao=versao, **campos)
        return None

    def criar(self, vinculo: Vinculo) -> None:
        with self._conexao() as db:
            db.execute("BEGIN IMMEDIATE")
            ids = (vinculo.a, vinculo.b)
            if (
                vinculo.a == vinculo.b
                or db.execute("SELECT 1 FROM vinculos WHERE a IN (?,?) OR b IN (?,?)", ids + ids).fetchone()
            ):
                raise Aviso("Um dos servidores já tem vínculo. Confira com `_cmd link`.")
            db.execute(
                "INSERT INTO vinculos VALUES (?,?,?,?,?)",
                (vinculo.codigo, *ids, vinculo.versao, self._json(vinculo)),
            )

    def salvar(self, vinculo: Vinculo, registro: tuple | None = None, *, execucao=None, backup=None) -> None:
        with self._conexao() as db:
            alterada = db.execute(
                "UPDATE vinculos SET dados=?, versao=versao+1 WHERE codigo=? AND versao=?",
                (self._json(vinculo), vinculo.codigo, vinculo.versao),
            )
            if not alterada.rowcount:
                raise VinculoAlterado("O vínculo mudou. Confira a prévia novamente.")
            if backup is not None:
                conteudo = json.dumps(backup, separators=(",", ":"))
                db.execute(
                    "INSERT INTO backups_permissoes VALUES (?,?,?,?,?,?,?,?)",
                    (
                        vinculo.codigo,
                        execucao.servidor
                        if hasattr(execucao, "servidor")
                        else vinculo.outro(execucao.origem),
                        execucao.lote,
                        str(execucao.autor),
                        int(execucao.inicio),
                        getattr(execucao, "acao", "push"),
                        conteudo,
                        hashlib.sha256(conteudo.encode()).hexdigest(),
                    ),
                )
            if registro:
                lote, autor, destino, acao, chave, antes, depois = registro
                db.execute(
                    """INSERT INTO historico
                    (codigo,lote,autor,destino,acao,item,antes,depois) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        vinculo.codigo,
                        lote,
                        str(autor),
                        destino,
                        acao,
                        chave,
                        json.dumps(antes),
                        json.dumps(depois),
                    ),
                )
                db.execute("DELETE FROM historico WHERE instante < strftime('%s','now','-30 days')")
            if execucao is not None:
                # A fila, os pares e o histórico avançam na mesma transação.
                # Um cancelamento concorrente nunca é sobrescrito pelo progresso.
                gravada = db.execute(
                    """INSERT INTO execucoes(codigo, lote, dados) VALUES (?, ?, ?)
                    ON CONFLICT(codigo) DO UPDATE SET dados=excluded.dados
                    WHERE execucoes.lote=excluded.lote""",
                    (vinculo.codigo, execucao.lote, execucao.serializar()),
                )
                if not gravada.rowcount:
                    raise VinculoAlterado("Já existe outro push entre esses servidores.")
                if execucao.esperas:
                    # O prazo é do servidor de destino e sobrevive ao cancelamento.
                    destino = (
                        execucao.servidor if hasattr(execucao, "servidor") else vinculo.outro(execucao.origem)
                    )
                    db.executemany(
                        """INSERT INTO limites(destino,fila,ate) VALUES (?,?,?)
                        ON CONFLICT(destino,fila) DO UPDATE SET ate=max(ate,excluded.ate)""",
                        [(destino, fila, ate) for fila, ate in execucao.esperas.items()],
                    )
        vinculo.versao += 1

    def backups(self, codigo, servidor):
        with self._conexao() as db:
            return db.execute(
                "SELECT lote,instante,acao FROM backups_permissoes WHERE codigo=? AND servidor=? ORDER BY rowid DESC",
                (codigo, servidor),
            ).fetchall()

    def backup(self, codigo, servidor, lote):
        with self._conexao() as db:
            linha = db.execute(
                "SELECT dados,sha256 FROM backups_permissoes WHERE codigo=? AND servidor=? AND lote=?",
                (codigo, servidor, lote),
            ).fetchone()
        if not linha:
            raise Aviso("Esse backup não pertence a este servidor e vínculo.")
        if hashlib.sha256(linha[0].encode()).hexdigest() != linha[1]:
            raise Aviso("Backup danificado. Nenhuma alteração será enviada.")
        return json.loads(linha[0])

    def limites(self, destino):
        with self._conexao() as db:
            db.execute("DELETE FROM limites WHERE ate <= CAST(strftime('%s','now') AS INTEGER)")
            return dict(db.execute("SELECT fila,ate FROM limites WHERE destino=?", (destino,)))

    def execucoes(self, codigo=None):
        with self._conexao() as db:
            return db.execute(
                "SELECT codigo, dados, cancelado FROM execucoes WHERE ? IS NULL OR codigo=?",
                (codigo, codigo),
            ).fetchall()

    def cancelar(self, codigo, lote):
        with self._conexao() as db:
            return bool(
                db.execute(
                    "UPDATE execucoes SET cancelado=1 WHERE codigo=? AND lote=?", (codigo, lote)
                ).rowcount
            )

    def trocar_painel(self, codigo, lote, canal, mensagem):
        with self._conexao() as db:
            db.execute("BEGIN IMMEDIATE")
            linha = db.execute(
                "SELECT dados FROM execucoes WHERE codigo=? AND lote=?", (codigo, lote)
            ).fetchone()
            if linha:
                dados = json.loads(linha[0])
                dados.update(canal=canal, mensagem=mensagem)
                db.execute("UPDATE execucoes SET dados=? WHERE codigo=?", (json.dumps(dados), codigo))

    def encerrar(self, codigo, lote):
        with self._conexao() as db:
            db.execute("DELETE FROM execucoes WHERE codigo=? AND lote=?", (codigo, lote))

    def excluir(self, vinculo: Vinculo) -> None:
        with self._conexao() as db:
            removida = db.execute(
                "DELETE FROM vinculos WHERE codigo=? AND versao=?", (vinculo.codigo, vinculo.versao)
            )
            if not removida.rowcount:
                raise Aviso("O vínculo já mudou. Abra o painel de novo.")
