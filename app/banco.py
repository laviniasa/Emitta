"""Conexão com o banco: SQLite (arquivo local e testes) ou Postgres (Neon, em produção).

O resto do sistema fala "SQLite" (marcadores ?, `with con:` para transação, linhas
acessadas por nome ou posição). Para o Postgres, `ConexaoPostgres` imita essa mesma
interface e traduz o pouco de SQL que muda entre os dois.

Qual banco usar: se a variável DATABASE_URL existir (postgresql://...), é o Postgres.
Senão, o arquivo SQLite de NFSE_BANCO.
"""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import date, datetime

# Tabelas com coluna id gerada (o INSERT devolve o id, como o lastrowid do SQLite).
TABELAS_COM_ID = {"clientes", "notas", "usuarios", "eventos", "documentos", "notas_recebidas",
                  "recorrencias", "notas_externas"}


class ConexaoSQLite(sqlite3.Connection):
    dialeto = "sqlite"


class ErroUnico(Exception):
    """Registro repetido (chave única). A mensagem tem 'UNIQUE', como no SQLite."""


def abrir(destino) -> sqlite3.Connection | "ConexaoPostgres":
    destino = str(destino)
    if destino.startswith(("postgres://", "postgresql://")):
        return ConexaoPostgres(destino)
    con = sqlite3.connect(destino, check_same_thread=False, factory=ConexaoSQLite)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


# ---------------------------------------------------------------- tradução do SQL

_INSERT = re.compile(r"^\s*INSERT\s+(?:OR\s+IGNORE\s+)?INTO\s+(\w+)", re.I)


def traduzir(sql: str) -> tuple[str, bool]:
    """SQL do SQLite -> Postgres. Devolve (sql, devolve_id)."""
    ignorar = bool(re.match(r"^\s*INSERT\s+OR\s+IGNORE\b", sql, re.I))
    sql = re.sub(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", sql, flags=re.I)
    sql = re.sub(r"\bIS\s+NOT\s+\?", "IS DISTINCT FROM ?", sql, flags=re.I)
    sql = re.sub(r"\bIS\s+\?", "IS NOT DISTINCT FROM ?", sql, flags=re.I)
    sql = sql.replace("%", "%%").replace("?", "%s")
    if ignorar:
        sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    m = _INSERT.match(sql)
    devolve_id = bool(m and m.group(1).lower() in TABELAS_COM_ID and "RETURNING" not in sql.upper())
    if devolve_id:
        sql = sql.rstrip().rstrip(";") + " RETURNING id"
    return sql, devolve_id


def esquema_postgres(esquema: str) -> str:
    s = esquema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace("BLOB", "BYTEA")
    # e-mail sem diferenciar maiúsculas: índice único em lower(email)
    s = s.replace("email TEXT NOT NULL UNIQUE COLLATE NOCASE", "email TEXT NOT NULL")
    # clientes e usuarios apontam um para o outro; no Postgres a tabela precisa existir antes
    s = s.replace("contador_id INTEGER REFERENCES usuarios(id),", "contador_id INTEGER,")
    return s + "\nCREATE UNIQUE INDEX IF NOT EXISTS usuarios_email ON usuarios (lower(email));\n"


def _valor(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, datetime):
        return v.isoformat(" ")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, memoryview):
        return bytes(v)
    return v


# ---------------------------------------------------------------- linhas e cursor

class Linha(dict):
    """Linha acessível por nome (linha["id"]) ou posição (linha[0]), como sqlite3.Row."""

    def __init__(self, nomes, valores):
        super().__init__(zip(nomes, valores))
        self._valores = list(valores)

    def __getitem__(self, chave):
        if isinstance(chave, int):
            return self._valores[chave]
        return super().__getitem__(chave)

    def keys(self):
        return super().keys()


class _Resultado:
    def __init__(self, linhas: list[Linha], rowcount: int, lastrowid):
        self._linhas = linhas
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._linhas[0] if self._linhas else None

    def fetchall(self):
        return list(self._linhas)

    def __iter__(self):
        return iter(self._linhas)


def _conectar_psycopg(url: str):
    import psycopg  # só é necessário em produção (Postgres)
    # prepare_threshold=None: sem "prepared statements", que falham no endereço com pooler do Neon
    return psycopg.connect(url, autocommit=True, connect_timeout=15, prepare_threshold=None)


class ConexaoPostgres:
    dialeto = "postgres"
    conectar = staticmethod(_conectar_psycopg)  # os testes trocam pelo driver local

    def __init__(self, url: str):
        self.url = url
        self._nivel = 0  # transações abertas com `with con:`
        self._con = self._nova_conexao()

    def _nova_conexao(self):
        ultimo = None
        for espera in (0, 1, 3):  # o Neon pode estar "acordando" (alguns segundos)
            time.sleep(espera)
            try:
                return self.conectar(self.url)
            except Exception as erro:  # noqa: BLE001
                ultimo = erro
        raise ultimo

    # -- transação: `with con:` como no SQLite (commit no fim, rollback se der erro)
    def __enter__(self):
        if self._nivel == 0:
            self._executar_cru("BEGIN", ())
        self._nivel += 1
        return self

    def __exit__(self, tipo, erro, tb):
        self._nivel -= 1
        if self._nivel == 0:
            self._executar_cru("ROLLBACK" if tipo else "COMMIT", ())
        return False

    def _executar_cru(self, sql, params):
        cur = self._con.cursor()
        try:
            cur.execute(sql, params or None)
        except Exception as erro:  # noqa: BLE001
            if getattr(erro, "sqlstate", None) == "23505":
                raise ErroUnico(f"UNIQUE constraint failed: {erro}") from erro
            raise
        return cur

    def _executar(self, sql, params):
        try:
            return self._executar_cru(sql, params)
        except ErroUnico:
            raise
        except Exception:
            # Conexão caiu (o Neon desliga quando fica parado)? Reconecta e tenta de novo,
            # mas só fora de transação, para não repetir metade de uma operação.
            if self._nivel == 0 and self._caiu():
                self._con = self._nova_conexao()
                return self._executar_cru(sql, params)
            raise

    def _caiu(self) -> bool:
        if getattr(self._con, "closed", False):
            return True
        try:
            self._con.cursor().execute("SELECT 1")
            return False
        except Exception:  # noqa: BLE001
            return True

    def execute(self, sql: str, params=()):
        pg, devolve_id = traduzir(sql)
        params = tuple(_valor(v) for v in params)
        if not params:  # sem parâmetros o driver não troca %% por %
            pg = pg.replace("%%", "%")
        cur = self._executar(pg, params)
        nomes = [getattr(d, "name", None) or d[0] for d in cur.description] if cur.description else []
        linhas = [Linha(nomes, l) for l in cur.fetchall()] if nomes else []
        lastrowid = linhas[0][0] if devolve_id and linhas else None
        return _Resultado(linhas, cur.rowcount, lastrowid)

    def executemany(self, sql: str, sequencia):
        pg, devolve_id = traduzir(sql)
        if devolve_id:
            pg = pg[: -len(" RETURNING id")]
        total = 0
        for params in sequencia:
            cur = self._executar(pg, tuple(_valor(v) for v in params))
            total += max(cur.rowcount, 0)
        return _Resultado([], total, None)

    def executescript(self, sql: str):
        self._executar(sql, ())  # sem parâmetros: vai como está (vários comandos)

    def colunas(self, tabela: str) -> set[str]:
        return {l[0] for l in self.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ?",
            (tabela,))}

    def close(self):
        self._con.close()
