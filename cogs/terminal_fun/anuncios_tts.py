from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


DIA = 86400
JANELA_TTS = 30 * DIA
DURACAO_MAXIMA = 30 * DIA


def ler_autodelete(valor: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,6})([smhd])", valor.casefold())
    if match:
        segundos = int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": DIA}[match[2]]
        if segundos <= DURACAO_MAXIMA:
            return segundos
    raise ValueError("Use um prazo de 1s a 30d, como `--autodelete 48h`.")


class HistoricoAnunciosTTS:
    def __init__(self, caminho: Path):
        self.caminho = caminho

    @contextmanager
    def _conectar(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.caminho)) as conexao, conexao:
            conexao.row_factory = sqlite3.Row
            yield conexao

    def iniciar(self) -> None:
        self.caminho.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._conectar() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS uso_tts (
                    mensagem TEXT PRIMARY KEY, servidor TEXT NOT NULL, canal TEXT NOT NULL,
                    sintetizado REAL, reproduzido REAL
                );
                CREATE TABLE IF NOT EXISTS anuncio (
                    codigo TEXT PRIMARY KEY, texto TEXT NOT NULL, autodelete INTEGER NOT NULL,
                    canal_painel TEXT NOT NULL, mensagem_painel TEXT NOT NULL,
                    ignorados INTEGER NOT NULL, relatado INTEGER NOT NULL DEFAULT 0,
                    recolhido INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS entrega (
                    codigo TEXT NOT NULL, servidor TEXT NOT NULL, canal TEXT NOT NULL,
                    estado TEXT NOT NULL DEFAULT 'pendente', mensagem TEXT, apagar_em REAL,
                    PRIMARY KEY (codigo, servidor)
                );
                CREATE INDEX IF NOT EXISTS entrega_estado ON entrega(estado);
                CREATE INDEX IF NOT EXISTS entrega_expira ON entrega(apagar_em)
                    WHERE apagar_em IS NOT NULL;
            """)
            # Um POST interrompido pode ter sido aceito pelo Discord.
            db.execute("UPDATE entrega SET estado = 'falhou' WHERE estado = 'enviando'")

    def registrar_uso(self, eventos: list[tuple[str, str, str, float | None, float | None]]) -> None:
        with self._conectar() as db:
            db.executemany("""
                INSERT INTO uso_tts VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(mensagem) DO UPDATE SET
                    sintetizado = COALESCE(sintetizado, excluded.sintetizado),
                    reproduzido = COALESCE(reproduzido, excluded.reproduzido)
            """, eventos)

    def limpar_uso(self, agora: float) -> None:
        limite = agora - JANELA_TTS
        with self._conectar() as db:
            db.execute("""
                DELETE FROM uso_tts
                WHERE COALESCE(sintetizado, 0) < ? AND COALESCE(reproduzido, 0) < ?
            """, (limite, limite))

    def canais_por_uso(self, agora: float) -> dict[int, list[int]]:
        limite = agora - JANELA_TTS
        with self._conectar() as db:
            linhas = db.execute("""
                SELECT servidor, canal FROM uso_tts
                WHERE reproduzido >= ? AND servidor IN (
                    SELECT servidor FROM uso_tts WHERE sintetizado >= ?
                )
                GROUP BY servidor, canal
                ORDER BY servidor, COUNT(*) DESC, SUM(reproduzido >= ?) DESC,
                         MAX(reproduzido) DESC, canal
            """, (limite, limite, agora - 7 * DIA))
            resultado: dict[int, list[int]] = {}
            for linha in linhas:
                resultado.setdefault(int(linha["servidor"]), []).append(int(linha["canal"]))
            return resultado

    def criar(
        self, codigo: str, texto: str, autodelete: int, painel: tuple[int, int],
        destinos: list[tuple[int, int]], ignorados: int,
    ) -> None:
        with self._conectar() as db:
            db.execute("""
                INSERT INTO anuncio (codigo, texto, autodelete, canal_painel, mensagem_painel, ignorados)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (codigo, texto, autodelete, str(painel[0]), str(painel[1]), ignorados))
            db.executemany("""
                INSERT INTO entrega (codigo, servidor, canal) VALUES (?, ?, ?)
            """, ((codigo, str(servidor), str(canal)) for servidor, canal in destinos))

    def reservar_envios(self, limite: int) -> list[sqlite3.Row]:
        with self._conectar() as db:
            db.execute("BEGIN IMMEDIATE")
            linhas = db.execute("""
                SELECT e.rowid AS entrega_id, e.codigo, e.servidor, e.canal, a.texto
                FROM entrega e JOIN anuncio a ON a.codigo = e.codigo
                WHERE e.estado = 'pendente' ORDER BY e.rowid LIMIT ?
            """, (limite,)).fetchall()
            db.executemany(
                "UPDATE entrega SET estado = 'enviando' WHERE rowid = ?",
                ((linha["entrega_id"],) for linha in linhas),
            )
            return linhas

    def concluir_envio(
        self, entrega_id: int, estado: str, agora: float,
        *, canal: int | None = None, mensagem: int | None = None,
    ) -> None:
        mensagem_id = str(mensagem) if mensagem is not None else None
        canal_id = str(canal) if canal is not None else None
        with self._conectar() as db:
            db.execute("""
                UPDATE entrega SET estado = ?, canal = COALESCE(?, canal), mensagem = ?,
                    apagar_em = CASE WHEN ? IS NULL THEN NULL ELSE (
                        SELECT CASE WHEN recolhido = 1 THEN ?
                                    WHEN autodelete > 0 THEN ? + autodelete END
                        FROM anuncio WHERE codigo = entrega.codigo
                    ) END
                WHERE rowid = ? AND estado = 'enviando'
            """, (estado, canal_id, mensagem_id, mensagem_id, agora, agora, entrega_id))

    def recolher(self, codigo: str, agora: float) -> bool:
        with self._conectar() as db:
            if not db.execute("UPDATE anuncio SET recolhido = 1 WHERE codigo = ?", (codigo,)).rowcount:
                return False
            db.execute("""
                UPDATE entrega SET estado = 'ignorado'
                WHERE codigo = ? AND estado = 'pendente'
            """, (codigo,))
            db.execute("""
                UPDATE entrega SET apagar_em = ?
                WHERE codigo = ? AND mensagem IS NOT NULL
            """, (agora, codigo))
            return True

    def exclusoes_vencidas(self, agora: float, limite: int) -> list[sqlite3.Row]:
        with self._conectar() as db:
            return db.execute("""
                SELECT rowid AS entrega_id, canal, mensagem FROM entrega
                WHERE apagar_em <= ? ORDER BY apagar_em LIMIT ?
            """, (agora, limite)).fetchall()

    def concluir_exclusao(self, entrega_id: int, *, tentar_em: float | None = None) -> None:
        with self._conectar() as db:
            db.execute("""
                UPDATE entrega SET apagar_em = ?, mensagem = CASE WHEN ? IS NULL THEN NULL ELSE mensagem END
                WHERE rowid = ?
            """, (tentar_em, tentar_em, entrega_id))

    def resumos(self, codigo: str | None = None) -> list[sqlite3.Row]:
        with self._conectar() as db:
            return db.execute("""
                SELECT a.codigo, a.canal_painel, a.mensagem_painel, a.recolhido,
                    COUNT(*) FILTER (WHERE e.estado IN ('pendente', 'enviando')) AS pendentes,
                    COUNT(*) FILTER (WHERE e.estado = 'enviado') AS enviados,
                    a.ignorados + COUNT(*) FILTER (WHERE e.estado = 'ignorado') AS ignorados,
                    COUNT(*) FILTER (WHERE e.estado = 'falhou') AS falhas,
                    COUNT(e.mensagem) AS mensagens_publicadas
                FROM anuncio a LEFT JOIN entrega e ON e.codigo = a.codigo
                WHERE (? IS NOT NULL AND a.codigo = ?) OR (? IS NULL AND a.relatado = 0)
                GROUP BY a.codigo
                HAVING ? IS NOT NULL OR pendentes = 0
            """, (codigo, codigo, codigo, codigo)).fetchall()

    def marcar_relatado(self, codigo: str) -> None:
        with self._conectar() as db:
            db.execute("UPDATE anuncio SET relatado = 1, texto = '' WHERE codigo = ?", (codigo,))
