"""Driver mínimo do Postgres, só para os testes rodarem num Postgres local sem instalar nada.

Fala o protocolo do Postgres direto (autenticação "trust", sem SSL) e imita o pouco do
psycopg que app/banco.py usa: connect(url) -> cursor().execute(sql, params), fetchall,
description, rowcount, closed e erros com .sqlstate. Em produção quem conecta é o psycopg.
"""

from __future__ import annotations

import socket
import struct
from decimal import Decimal
from urllib.parse import urlparse


class ErroPG(Exception):
    def __init__(self, campos: dict):
        self.sqlstate = campos.get("C")
        super().__init__(f"{campos.get('S', 'ERROR')}: {campos.get('M', '')} ({self.sqlstate})")


def _literal(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float, Decimal)):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "'\\x" + bytes(v).hex() + "'::bytea"
    return "'" + str(v).replace("'", "''") + "'"


def _montar(sql: str, params) -> str:
    if params is None:
        return sql
    params = list(params)
    saida, i = [], 0
    while i < len(sql):
        if sql.startswith("%%", i):
            saida.append("%"); i += 2
        elif sql.startswith("%s", i):
            saida.append(_literal(params.pop(0))); i += 2
        else:
            saida.append(sql[i]); i += 1
    assert not params, "sobraram parâmetros"
    return "".join(saida)


def _converter(oid: int, bruto: bytes | None):
    if bruto is None:
        return None
    t = bruto.decode()
    if oid in (20, 21, 23, 26):
        return int(t)
    if oid == 16:
        return t == "t"
    if oid in (700, 701):
        return float(t)
    if oid == 1700:
        return int(t) if "." not in t else Decimal(t)
    if oid == 17:
        return bytes.fromhex(t[2:])
    return t


class Cursor:
    def __init__(self, con: "Conexao"):
        self.con = con
        self.description = None
        self.rowcount = -1
        self._linhas: list = []

    def execute(self, sql: str, params=None):
        self.description, self._linhas, self.rowcount = self.con._consulta(_montar(sql, params))

    def fetchall(self):
        return list(self._linhas)

    def fetchone(self):
        return self._linhas[0] if self._linhas else None


class Conexao:
    def __init__(self, url: str):
        u = urlparse(url)
        self.closed = False
        self.s = socket.create_connection((u.hostname or "127.0.0.1", u.port or 5432))
        corpo = b"".join(k.encode() + b"\0" + v.encode() + b"\0" for k, v in
                         (("user", u.username or "postgres"), ("database", (u.path or "/postgres")[1:] or "postgres"))) + b"\0"
        self.s.sendall(struct.pack("!ii", len(corpo) + 8, 196608) + corpo)
        while True:
            tipo, dados = self._ler()
            if tipo == b"R" and struct.unpack("!i", dados[:4])[0] != 0:
                raise RuntimeError("o Postgres local precisa de autenticação 'trust'")
            if tipo == b"E":
                raise ErroPG(self._campos(dados))
            if tipo == b"Z":
                break

    def _ler_exato(self, n: int) -> bytes:
        partes = b""
        while len(partes) < n:
            p = self.s.recv(n - len(partes))
            if not p:
                self.closed = True
                raise ConnectionError("conexão fechada")
            partes += p
        return partes

    def _ler(self):
        cab = self._ler_exato(5)
        return cab[:1], self._ler_exato(struct.unpack("!i", cab[1:])[0] - 4)

    @staticmethod
    def _campos(dados: bytes) -> dict:
        return {p[:1].decode(): p[1:].decode() for p in dados.split(b"\0") if p}

    def _consulta(self, sql: str):
        corpo = sql.encode() + b"\0"
        self.s.sendall(b"Q" + struct.pack("!i", len(corpo) + 4) + corpo)
        descricao, linhas, oids, contagem, erro = None, [], [], -1, None
        while True:
            tipo, d = self._ler()
            if tipo == b"T":
                n = struct.unpack("!h", d[:2])[0]; pos = 2; descricao, oids, linhas = [], [], []
                for _ in range(n):
                    fim = d.index(b"\0", pos); nome = d[pos:fim].decode(); pos = fim + 1
                    oid = struct.unpack("!i", d[pos + 6:pos + 10])[0]; pos += 18
                    descricao.append((nome,)); oids.append(oid)
            elif tipo == b"D":
                n = struct.unpack("!h", d[:2])[0]; pos = 2; valores = []
                for i in range(n):
                    tam = struct.unpack("!i", d[pos:pos + 4])[0]; pos += 4
                    if tam < 0:
                        valores.append(None)
                    else:
                        valores.append(_converter(oids[i], d[pos:pos + tam])); pos += tam
                linhas.append(tuple(valores))
            elif tipo == b"C":
                ultimo = d.rstrip(b"\0").decode().split()[-1]
                contagem = int(ultimo) if ultimo.isdigit() else -1
            elif tipo == b"E":
                erro = ErroPG(self._campos(d))
            elif tipo == b"Z":
                break
        if erro:
            raise erro
        return descricao, linhas, contagem

    def cursor(self):
        return Cursor(self)

    def close(self):
        self.closed = True
        self.s.close()


def connect(url: str) -> Conexao:
    return Conexao(url)
