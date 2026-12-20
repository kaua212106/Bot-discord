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


# ---------------------------------------------------------------------------
# Integração opcional com discord.py 2.x
# ---------------------------------------------------------------------------
# Este Cog só é carregado quando o bot principal importar setup(bot).
# Ele não inicia um segundo bot e não altera o arquivo bot.py.
try:
    import discord
    from discord import app_commands
    from discord.ext import commands
except ImportError:  # permite usar/testar o núcleo sem discord.py instalado
    discord = None
    app_commands = None
    commands = None


if commands is not None:
    class CriadorFFCog(commands.Cog):
        """Comandos /ff para administrar o núcleo do criador de salas."""

        ff = app_commands.Group(
            name="ff",
            description="Painel e gerenciamento do sistema de salas Free Fire",
        )

        def __init__(self, bot: commands.Bot):
            self.bot = bot
            self.sistema = CriadorFF()

        @ff.command(name="painel", description="Abre o painel de configuração do Criador FF")
        @app_commands.guild_only()
        async def painel(self, interaction: discord.Interaction):
            embed = discord.Embed(
                title="🎮 Painel do Criador FF",
                description=(
                    "Gerencie os modos e acompanhe as partidas registradas.\n\n"
                    "**Atenção:** este módulo ainda não cria nem inicia salas dentro "
                    "do Free Fire. Ele organiza os dados e está preparado para uma "
                    "futura integração autorizada."
                ),
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="Modos cadastrados",
                value=(
                    "📱 Mobile — Gelo infinito / Gelo normal\n"
                    "🔀 Misto — Gelo infinito / Gelo normal\n"
                    "🖥️ Emulador — Gelo infinito / Gelo normal\n"
                    "👊 Full soco — Só capa / Normal\n"
                    "❤️ 1 vida — configuração pendente"
                ),
                inline=False,
            )
            embed.add_field(
                name="Comandos disponíveis",
                value=(
                    "`/ff modos` — consultar modos e predefinições\n"
                    "`/ff partida-criar` — registrar uma partida\n"
                    "`/ff partidas` — listar partidas\n"
                    "`/ff confirmar-go` — jogador confirma sua participação\n"
                    "`/ff partida-info` — consultar uma partida\n"
                    "`/ff sala-registrar` — registrar ID e senha obtidos legitimamente\n"
                    "`/ff cancelar` — cancelar uma partida\n"
                    "`/ff vencedor` — registrar o vencedor"
                ),
                inline=False,
            )
            embed.set_footer(text="Painel administrativo • Criador FF")
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @ff.command(name="modos", description="Mostra os modos e configurações predefinidas")
        @app_commands.guild_only()
        async def modos(self, interaction: discord.Interaction):
            embed = discord.Embed(title="📋 Modos e predefinições", color=discord.Color.blurple())
            for modo, configs in MODOS.items():
                nomes = {
                    "gelo_infinito": "Gelo infinito",
                    "gelo_normal": "Gelo normal",
                    "so_capa": "Só capa",
                    "normal": "Normal",
                    "configuracao_a_confirmar": "A definir",
                }
                embed.add_field(
                    name=modo.replace("_", " ").title(),
                    value=" • ".join(nomes.get(c, c) for c in configs),
                    inline=True,
                )
            embed.set_footer(text="O modo 1 vida ainda precisa ter suas regras confirmadas.")
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @ff.command(name="partida-criar", description="Registra uma partida entre dois jogadores")
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        @app_commands.describe(
            jogador1="Primeiro jogador",
            jogador2="Segundo jogador",
            modo="mobile, misto, emulador ou full_soco",
            configuracao="Configuração predefinida do modo",
            mapa="Mapa opcional",
        )
        @app_commands.choices(modo=[
            app_commands.Choice(name="Mobile", value="mobile"),
            app_commands.Choice(name="Misto", value="misto"),
            app_commands.Choice(name="Emulador", value="emulador"),
            app_commands.Choice(name="Full soco", value="full_soco"),
        ])
        @app_commands.choices(configuracao=[
            app_commands.Choice(name="Gelo infinito", value="gelo_infinito"),
            app_commands.Choice(name="Gelo normal", value="gelo_normal"),
            app_commands.Choice(name="Só capa", value="so_capa"),
            app_commands.Choice(name="Normal", value="normal"),
        ])
        async def partida_criar(
            self,
            interaction: discord.Interaction,
            jogador1: discord.Member,
            jogador2: discord.Member,
            modo: app_commands.Choice[str],
            configuracao: app_commands.Choice[str],
            mapa: Optional[str] = None,
        ):
            try:
                partida = self.sistema.criar_partida(
                    jogador1.id, jogador2.id, modo.value, configuracao.value, mapa
                )
            except (ValueError, PermissionError) as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return

            embed = discord.Embed(title="✅ Partida registrada", color=discord.Color.green())
            embed.add_field(name="Código", value=f"`{partida['id']}`", inline=False)
            embed.add_field(name="Jogadores", value=f"{jogador1.mention} × {jogador2.mention}", inline=False)
            embed.add_field(name="Modo", value=f"{modo.name} • {configuracao.name}", inline=True)
            embed.add_field(name="Estado", value="Aguardando integração/sala", inline=True)
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @ff.command(name="confirmar-go", description="Confirma sua participação na partida pelo código")
        @app_commands.guild_only()
        async def confirmar_go(self, interaction: discord.Interaction, codigo: str):
            try:
                partida = self.sistema.confirmar_go(codigo, interaction.user.id)
            except (ValueError, KeyError, PermissionError) as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return
            if partida["status"] == "INICIADA":
                texto = (
                    "✅ Os dois jogadores confirmaram. O sistema marcou as confirmações "
                    "como concluídas; isso **não inicia o Free Fire automaticamente**."
                )
            else:
                texto = f"✅ Confirmação registrada. Confirmações: {len(partida['confirmacao_go'])}/2."
            await interaction.response.send_message(texto, ephemeral=True)

        @ff.command(name="partidas", description="Lista as partidas registradas")
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def partidas(self, interaction: discord.Interaction):
            partidas = self.sistema.listar_partidas()[:10]
            if not partidas:
                await interaction.response.send_message("Ainda não há partidas registradas.", ephemeral=True)
                return
            linhas = []
            for p in partidas:
                linhas.append(
                    f"`{p['id'][:8]}` • <@{p['jogador1_id']}> × <@{p['jogador2_id']}> "
                    f"• **{p['modo']}** • `{p['status']}`"
                )
            await interaction.response.send_message("\n".join(linhas), ephemeral=True)

        @ff.command(name="partida-info", description="Consulta os detalhes de uma partida")
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def partida_info(self, interaction: discord.Interaction, codigo: str):
            try:
                p = self.sistema.obter_partida(codigo)
            except KeyError:
                # Aceita também os primeiros 8 caracteres do código, desde que únicos.
                encontrados = [x for x in self.sistema.listar_partidas() if x["id"].startswith(codigo)]
                if len(encontrados) != 1:
                    await interaction.response.send_message("Partida não encontrada ou código abreviado ambíguo.", ephemeral=True)
                    return
                p = encontrados[0]
            embed = discord.Embed(title=f"Partida {p['id'][:8]}", color=discord.Color.blurple())
            embed.add_field(name="Jogadores", value=f"<@{p['jogador1_id']}> × <@{p['jogador2_id']}>", inline=False)
            embed.add_field(name="Modo", value=f"{p['modo']} / {p['configuracao']}", inline=True)
            embed.add_field(name="Estado", value=p["status"], inline=True)
            embed.add_field(name="Confirmações GO", value=f"{len(p['confirmacao_go'])}/2", inline=True)
            if p.get("room_id"):
                embed.add_field(name="ID da sala", value=p["room_id"], inline=True)
                embed.add_field(name="Senha", value="Registrada (oculta neste resumo)", inline=True)
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @ff.command(name="sala-registrar", description="Registra os dados de uma sala já criada por meio autorizado")
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def sala_registrar(
            self,
            interaction: discord.Interaction,
            codigo: str,
            id_sala: str,
            senha: str,
            mapa: Optional[str] = None,
        ):
            try:
                p = self.sistema.registrar_sala(codigo, id_sala, senha, mapa)
            except (ValueError, KeyError) as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return
            await interaction.response.send_message(
                f"✅ Dados registrados para a partida `{p['id'][:8]}`. "
                "A senha foi armazenada no banco local.", ephemeral=True
            )

        @ff.command(name="cancelar", description="Cancela uma partida registrada")
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def cancelar(self, interaction: discord.Interaction, codigo: str, motivo: Optional[str] = None):
            try:
                p = self.sistema.cancelar_partida(codigo, motivo)
            except (ValueError, KeyError) as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return
            await interaction.response.send_message(f"🛑 Partida `{p['id'][:8]}` cancelada.", ephemeral=True)

        @ff.command(name="vencedor", description="Registra o vencedor de uma partida")
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def vencedor(self, interaction: discord.Interaction, codigo: str, vencedor: discord.Member):
            try:
                p = self.sistema.finalizar_partida(codigo, vencedor.id)
            except (ValueError, KeyError) as exc:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                return
            await interaction.response.send_message(
                f"🏆 {vencedor.mention} registrado como vencedor da partida `{p['id'][:8]}`.",
                ephemeral=True,
            )

        @ff.error
        async def ff_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
            if isinstance(error, app_commands.MissingPermissions):
                mensagem = "Você precisa ser administrador para usar esse comando."
            else:
                mensagem = "Não foi possível executar o comando. Verifique os dados e tente novamente."
            if interaction.response.is_done():
                await interaction.followup.send(mensagem, ephemeral=True)
            else:
                await interaction.response.send_message(mensagem, ephemeral=True)


async def setup(bot):
    """Carregador padrão para discord.py: await bot.load_extension('criador_ff')."""
    if commands is None:
        raise RuntimeError("Instale discord.py 2.x para carregar os comandos /ff.")
    await bot.add_cog(CriadorFFCog(bot))
