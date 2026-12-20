"""
criador_ff.py
---------------
Núcleo independente para preparar e gerenciar partidas de Free Fire.

IMPORTANTE:
- Este módulo NÃO cria salas dentro do Free Fire.
- Não chama APIs de terceiros nem automatiza o cliente do jogo.
- Ele mantém partidas e configurações em um banco SQLite local.
- Quando houver uma integração oficial/autorizada, ela poderá ser conectada
  sem precisar reescrever o bot.py.

Uso básico:
    from criador_ff import CriadorFF

    ff = CriadorFF()
    partida = ff.criar_partida(
        jogador1_id=123,
        jogador2_id=456,
        modo="mobile",
        configuracao="gelo_infinito",
    )
    print(partida)

O banco "partidas_ff.db" é criado automaticamente na mesma pasta deste arquivo.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "partidas_ff.db"


# Catálogo inicial. As opções que ainda precisam ser confirmadas ficam marcadas.
MODOS = {
    "mobile": ["gelo_infinito", "gelo_normal"],
    "misto": ["gelo_infinito", "gelo_normal"],
    "emulador": ["gelo_infinito", "gelo_normal"],
    "full_soco": ["so_capa", "normal"],
    "1_vida": ["configuracao_a_confirmar"],
}


STATUS = {
    "AGUARDANDO_INTEGRACAO",
    "SALA_REGISTRADA",
    "AGUARDANDO_GO",
    "INICIADA",
    "FINALIZADA",
    "CANCELADA",
}


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CriadorFF:
    """Gerencia partidas localmente, sem alterar ou importar o bot Discord."""

    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = str(db_path)
        self._inicializar_banco()

    def _conectar(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    def _inicializar_banco(self) -> None:
        with self._conectar() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS partidas (
                    id TEXT PRIMARY KEY,
                    jogador1_id TEXT NOT NULL,
                    jogador2_id TEXT NOT NULL,
                    modo TEXT NOT NULL,
                    configuracao TEXT NOT NULL,
                    status TEXT NOT NULL,
                    room_id TEXT,
                    room_password TEXT,
                    mapa TEXT,
                    confirmacao_go TEXT NOT NULL DEFAULT '[]',
                    vencedor_id TEXT,
                    observacoes TEXT,
                    criado_em TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _validar_modo(modo: str, configuracao: str) -> None:
        modo = modo.strip().lower()
        configuracao = configuracao.strip().lower()

        if modo not in MODOS:
            raise ValueError(
                f"Modo inválido: {modo}. Opções: {', '.join(MODOS)}"
            )

        if configuracao not in MODOS[modo]:
            opcoes = ", ".join(MODOS[modo])
            raise ValueError(
                f"Configuração inválida para {modo}. Opções: {opcoes}"
            )

        if configuracao == "configuracao_a_confirmar":
            raise ValueError(
                "As configurações do modo 1 vida ainda precisam ser definidas."
            )

    @staticmethod
    def _serializar(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["confirmacao_go"] = json.loads(item["confirmacao_go"])
        # Nunca expõe senha da sala por listagem/resumo.
        return item

    def criar_partida(
        self,
        jogador1_id: int | str,
        jogador2_id: int | str,
        modo: str,
        configuracao: str,
        mapa: Optional[str] = None,
        observacoes: Optional[str] = None,
    ) -> dict[str, Any]:
        """Registra uma partida; não cria uma sala dentro do jogo."""
        if str(jogador1_id) == str(jogador2_id):
            raise ValueError("Os dois jogadores precisam ser diferentes.")

        self._validar_modo(modo, configuracao)

        partida_id = uuid.uuid4().hex
        agora = _agora()

        with self._conectar() as con:
            con.execute(
                """
                INSERT INTO partidas (
                    id, jogador1_id, jogador2_id, modo, configuracao,
                    status, mapa, observacoes, criado_em, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    partida_id,
                    str(jogador1_id),
                    str(jogador2_id),
                    modo.lower(),
                    configuracao.lower(),
                    "AGUARDANDO_INTEGRACAO",
                    mapa,
                    observacoes,
                    agora,
                    agora,
                ),
            )

        return self.obter_partida(partida_id)

    def obter_partida(self, partida_id: str) -> dict[str, Any]:
        with self._conectar() as con:
            row = con.execute(
                "SELECT * FROM partidas WHERE id = ?", (partida_id,)
            ).fetchone()

        if row is None:
            raise KeyError("Partida não encontrada.")

        return self._serializar(row)

    def listar_partidas(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        with self._conectar() as con:
            if status:
                status = status.upper()
                if status not in STATUS and status != "AGUARDANDO_INTEGRACAO":
                    raise ValueError("Status inválido.")
                rows = con.execute(
                    "SELECT * FROM partidas WHERE status = ? ORDER BY criado_em DESC",
                    (status,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM partidas ORDER BY criado_em DESC"
                ).fetchall()

        return [self._serializar(row) for row in rows]

    def registrar_sala(
        self,
        partida_id: str,
        room_id: str,
        room_password: str,
        mapa: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Registra dados de uma sala obtidos por um meio autorizado.
        Não cria a sala; apenas guarda os dados fornecidos.
        """
        if not room_id.strip() or not room_password.strip():
            raise ValueError("ID e senha da sala são obrigatórios.")

        partida = self.obter_partida(partida_id)
        if partida["status"] not in {"AGUARDANDO_INTEGRACAO", "SALA_REGISTRADA"}:
            raise ValueError("Esta partida não aceita novos dados de sala.")

        with self._conectar() as con:
            con.execute(
                """
                UPDATE partidas
                SET room_id = ?, room_password = ?, mapa = COALESCE(?, mapa),
                    status = ?, atualizado_em = ?
                WHERE id = ?
                """,
                (
                    room_id.strip(),
                    room_password.strip(),
                    mapa,
                    "AGUARDANDO_GO",
                    _agora(),
                    partida_id,
                ),
            )

        return self.obter_partida(partida_id)

    def confirmar_go(self, partida_id: str, jogador_id: int | str) -> dict[str, Any]:
        partida = self.obter_partida(partida_id)

        if partida["status"] != "AGUARDANDO_GO":
            raise ValueError("A partida ainda não está aguardando confirmações GO.")

        jogador_id = str(jogador_id)
        jogadores = {partida["jogador1_id"], partida["jogador2_id"]}

        if jogador_id not in jogadores:
            raise PermissionError("Este jogador não participa da partida.")

        confirmacoes = set(partida["confirmacao_go"])
        confirmacoes.add(jogador_id)

        novo_status = (
            "INICIADA" if confirmacoes == jogadores else "AGUARDANDO_GO"
        )

        with self._conectar() as con:
            con.execute(
                """
                UPDATE partidas
                SET confirmacao_go = ?, status = ?, atualizado_em = ?
                WHERE id = ?
                """,
                (
                    json.dumps(sorted(confirmacoes)),
                    novo_status,
                    _agora(),
                    partida_id,
                ),
            )

        # "INICIADA" aqui significa que ambos confirmaram no sistema.
        # O início real dentro do Free Fire exige integração autorizada.
        return self.obter_partida(partida_id)

    def finalizar_partida(
        self, partida_id: str, vencedor_id: int | str
    ) -> dict[str, Any]:
        partida = self.obter_partida(partida_id)
        vencedor_id = str(vencedor_id)

        if vencedor_id not in {
            partida["jogador1_id"],
            partida["jogador2_id"],
        }:
            raise ValueError("O vencedor precisa ser um dos jogadores.")

        if partida["status"] not in {"INICIADA", "AGUARDANDO_GO"}:
            raise ValueError("Esta partida não pode ser finalizada neste estado.")

        with self._conectar() as con:
            con.execute(
                """
                UPDATE partidas
                SET vencedor_id = ?, status = 'FINALIZADA', atualizado_em = ?
                WHERE id = ?
                """,
                (vencedor_id, _agora(), partida_id),
            )

        return self.obter_partida(partida_id)

    def cancelar_partida(self, partida_id: str, motivo: Optional[str] = None) -> dict[str, Any]:
        partida = self.obter_partida(partida_id)

        if partida["status"] in {"FINALIZADA", "CANCELADA"}:
            raise ValueError("A partida já foi encerrada.")

        with self._conectar() as con:
            con.execute(
                """
                UPDATE partidas
                SET status = 'CANCELADA', observacoes = ?, atualizado_em = ?
                WHERE id = ?
                """,
                (motivo, _agora(), partida_id),
            )

        return self.obter_partida(partida_id)

    def obter_dados_privados_da_sala(self, partida_id: str) -> dict[str, Optional[str]]:
        """Retorna ID/senha apenas para uso interno autorizado pelo bot."""
        partida = self.obter_partida(partida_id)
        return {
            "room_id": partida["room_id"],
            "room_password": partida["room_password"],
        }


if __name__ == "__main__":
    # Verificação simples: inicializa o banco e mostra os modos disponíveis.
    sistema = CriadorFF()
    print("Núcleo do Criador FF inicializado.")
    print(f"Banco de dados: {DB_PATH}")
    print("Modos disponíveis:")
    for modo, configuracoes in MODOS.items():
        print(f" - {modo}: {', '.join(configuracoes)}")
    print(
        "\nAviso: este módulo gerencia partidas, mas ainda não cria "
        "salas dentro do Free Fire."
    )
