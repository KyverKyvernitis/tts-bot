from __future__ import annotations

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
    # Exceções locais de membros e integrações ficam no próprio servidor.
    locais: list = field(default_factory=list)

    @property
    def nome(self) -> str:
        return self.dados["name"]


@dataclass
class Servidor:
    id: str
    itens: dict[str, Item]
    recursos: set[str] = field(default_factory=set)
    protegidos: set[str] = field(default_factory=set)
    permissoes: int = 0
    hierarquia: tuple[int, int] = (0, 0)
    ausencias: set[str] = field(default_factory=set)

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
            yield db

    @staticmethod
    def _json(vinculo):
        return json.dumps(
            {"pares": vinculo.pares, "bases": vinculo.bases, "pendentes": vinculo.pendentes},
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
            return Vinculo(a, b, codigo=codigo, versao=versao, **json.loads(dados))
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

    def salvar(self, vinculo: Vinculo, registro: tuple | None = None) -> None:
        with self._conexao() as db:
            alterada = db.execute(
                "UPDATE vinculos SET dados=?, versao=versao+1 WHERE codigo=? AND versao=?",
                (self._json(vinculo), vinculo.codigo, vinculo.versao),
            )
            if not alterada.rowcount:
                raise VinculoAlterado("O vínculo mudou. Confira a prévia novamente.")
            if registro:
                lote, autor, destino, acao, chave, antes, depois = registro
                db.execute(
                    """INSERT INTO historico
                    (codigo,lote,autor,destino,acao,item,antes,depois) VALUES (?,?,?,?,?,?,?,?)""",
                    (vinculo.codigo, lote, str(autor), destino, acao, chave, json.dumps(antes), json.dumps(depois)),
                )
                db.execute("DELETE FROM historico WHERE instante < strftime('%s','now','-30 days')")
        vinculo.versao += 1

    def excluir(self, vinculo: Vinculo) -> None:
        with self._conexao() as db:
            removida = db.execute(
                "DELETE FROM vinculos WHERE codigo=? AND versao=?", (vinculo.codigo, vinculo.versao)
            )
            if not removida.rowcount:
                raise Aviso("O vínculo já mudou. Abra o painel de novo.")
