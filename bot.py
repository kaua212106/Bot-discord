import asyncio
import io
import json
import os
import random
import re
import signal
import sys
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import tasks

# ===== CONFIGURAÇÕES =====
TOKEN = os.getenv("DISCORD_TOKEN")           # nunca escreva o token no código
CARGO_LIDER = "Sub dono"                     # nome exato do cargo (o dono do servidor já conta)
CARGO_ADM = "ADM"
CATEGORIA_SALAS = "Salas"
VALORES = [100, 50, 40, 30, 20, 10, 5, 4, 3, 2, 1,
           0.90, 0.80, 0.70, 0.60, 0.50, 0.40, 0.30, 0.20, 0.10]

filas = {}        # id da mensagem -> (id do jogador, modo)
trava = asyncio.Lock()


def reais(v):
    return f"R$ {v:.2f}".replace(".", ",")


trava_rank = asyncio.Lock()


# ===== DADOS NO DISCORD: leitura segura e backup diário =====
class DadosCorrompidos(Exception):
    """O arquivo de dados está ilegível ou sumiu. A ação é travada para não sobrescrever nada."""
    def __init__(self, nome):
        super().__init__(nome)
        self.nome = nome


NOME_CANAL_BACKUP = "backup-dados"
BACKUP_INTERVALO = 24 * 3600     # um backup por dia
BACKUPS_GUARDADOS = 14           # quantos backups manter
ultimo_alerta = {}


def permissoes_ocultas(guild):
    return {guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                  attach_files=True, read_message_history=True)}


async def canal_dados(guild, nome):
    canal = discord.utils.get(guild.text_channels, name=nome)
    if canal is None:
        canal = await guild.create_text_channel(nome, overwrites=permissoes_ocultas(guild))
    return canal


async def backups_de(guild, chave, limite=60):
    # devolve [(mensagem, anexo)] do mais novo para o mais antigo
    canal = discord.utils.get(guild.text_channels, name=NOME_CANAL_BACKUP)
    if canal is None:
        return []
    achados = []
    async for msg in canal.history(limit=limite):
        if msg.author != guild.me:
            continue
        for anexo in msg.attachments:
            if anexo.filename.startswith(chave + "-"):
                achados.append((msg, anexo))
    return achados


async def alertar_travado(guild, chave):
    agora = time.monotonic()
    if agora - ultimo_alerta.get(chave, -1e9) < 600:      # no máximo um aviso a cada 10 minutos
        return
    ultimo_alerta[chave] = agora
    try:
        canal = await canal_equipe(guild, "alertas-bot")
        await canal.send(
            f"🚨 <@{guild.owner_id}> os dados de **{chave}** estão ilegíveis ou sumiram. "
            "O bot travou tudo que usa esse arquivo para não apagar os saldos. "
            "Use `/restaurar_backup` para voltar ao último backup.")
    except discord.HTTPException as e:
        print(f"Não consegui avisar sobre {chave}: {e!r}")


async def ler_dados(guild, nome_canal, chave, padrao):
    canal = await canal_dados(guild, nome_canal)
    async for msg in canal.history(limit=10):
        if msg.author == guild.me and msg.attachments:
            try:
                dados = json.loads(await msg.attachments[0].read())
                if not isinstance(dados, dict):
                    raise ValueError("formato inesperado")
            except ValueError as e:                        # arquivo corrompido: NÃO começa vazio
                await alertar_travado(guild, chave)
                raise DadosCorrompidos(chave) from e
            return canal, msg, dados
    if await backups_de(guild, chave, limite=30):          # já existiu backup, então o arquivo sumiu
        await alertar_travado(guild, chave)
        raise DadosCorrompidos(chave)
    return canal, None, padrao                             # primeiro uso de verdade


async def sem_travar(coro):
    try:
        await coro
    except DadosCorrompidos:
        pass


# os pontos ficam num arquivo dentro do Discord, então valem em qualquer celular
async def abrir_ranking(guild):
    canal, msg, dados = await ler_dados(
        guild, "ranking-dados", "ranking",
        {"pontos": {}, "salas": [], "historico_partidas": {}}
    )
    dados.setdefault("pontos", {})
    dados.setdefault("salas", [])
    dados.setdefault("historico_partidas", {})
    return canal, msg, dados


async def fazer_backup(guild):
    canal = await canal_dados(guild, NOME_CANAL_BACKUP)
    async for ultimo in canal.history(limit=1):
        if (discord.utils.utcnow() - ultimo.created_at).total_seconds() < BACKUP_INTERVALO:
            return False
    carimbo = discord.utils.utcnow().strftime("%Y-%m-%d_%H%M")
    arquivos = []
    for chave, abrir, trava_x in (("ranking", abrir_ranking, trava_rank),
                                  ("carteira", abrir_carteiras, trava_carteira),
                                  ("financeiro-adm", abrir_financeiro_adm, trava_financeiro),
                                  ("org-config", abrir_dados_org, trava_org),
                                  ("auditoria", abrir_auditoria, trava_org),
                                  ("reputacao", abrir_reputacao, trava_org),
                                  ("contestacoes", abrir_contestacoes, trava_org)):
        try:
            async with trava_x:
                _, msg, dados = await abrir(guild)
        except DadosCorrompidos:
            continue                                       # nunca faz backup de dado estragado
        if msg is None:
            continue
        bruto = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        arquivos.append(discord.File(io.BytesIO(bruto), f"{chave}-{carimbo}.json"))
    if not arquivos:
        return False
    await canal.send(f"💾 Backup automático de {carimbo.replace('_', ' ')} (UTC)", files=arquivos)
    antigos = [m async for m in canal.history(limit=100) if m.author == guild.me]
    for m in antigos[BACKUPS_GUARDADOS:]:
        await m.delete()
    return True


@tasks.loop(hours=1)
async def backup_diario():
    for g in bot.guilds:
        try:
            await fazer_backup(g)
        except Exception as e:
            print(f"Falha no backup: {e!r}")


async def salvar_ranking(canal, msg, dados):
    arquivo = discord.File(io.BytesIO(json.dumps(dados).encode()), "ranking.json")
    if msg:
        await msg.edit(attachments=[arquivo])
    else:
        await canal.send(file=arquivo)
    await painel_ranking(canal.guild)


def ordenar(dados):
    return sorted(dados["pontos"].items(), key=lambda x: -x[1])


def embed_top(dados, n):
    linhas = [f"**{i}º** <@{u}> — {p} vitória(s)" for i, (u, p) in enumerate(ordenar(dados)[:n], 1)]
    e = discord.Embed(title=f"🏆 Top {n}", color=0xE5C07B,
                      description="\n".join(linhas) or "Ninguém pontuou ainda.")
    e.set_footer(text="Cada vitória vale 1 ponto.")
    return e


async def canal_historico(g):
    canal = discord.utils.get(g.text_channels, name="historico-partidas")
    if canal is None:
        ver = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
        perms = {g.default_role: discord.PermissionOverwrite(view_channel=False),
                 g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)}
        cargo = discord.utils.get(g.roles, name=CARGO_LIDER)
        if cargo:
            perms[cargo] = ver
        canal = await g.create_text_channel("historico-partidas", overwrites=perms)
    return canal


class Desfazer(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Desfazer vencedor", style=discord.ButtonStyle.secondary, custom_id="desfazer")
    async def desfazer(self, it: discord.Interaction, _):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
        await it.response.defer()
        e = it.message.embeds[0]
        sala = e.footer.text.split()[-1]
        async with trava_rank:
            canal, msg, dados = await abrir_ranking(it.guild)
            r = dados.get("resultados", {}).pop(sala, None)
            if r is None:
                return await it.followup.send("Esse resultado já foi desfeito.", ephemeral=True)
            vencedor = str(r[0])
            premio_centavos = int(r[2]) if len(r) > 2 else 0
            if premio_centavos:
                async with trava_carteira:
                    canal_carteira, msg_carteira, carteira = await abrir_carteiras(it.guild)
                    movimentos = carteira.setdefault("movimentos", [])
                    ja_estornado = any(
                        m.get("tipo") == "debito" and int(m.get("partida", 0)) == int(sala)
                        for m in movimentos
                    )
                    if not ja_estornado:
                        saldo = int(carteira.setdefault("saldos_centavos", {}).get(vencedor, 0))
                        if saldo < premio_centavos:
                            return await it.followup.send(
                                "Não foi possível desfazer: o prêmio já não está totalmente disponível na carteira.",
                                ephemeral=True)
                        carteira["saldos_centavos"][vencedor] = saldo - premio_centavos
                        movimentos.append({
                            "tipo": "debito", "usuario": vencedor, "valor_centavos": premio_centavos,
                            "descricao": f"Estorno do prêmio da partida {sala}",
                            "partida": int(sala), "quando": int(time.time())})
                        carteira["movimentos"] = movimentos[-500:]
                        await salvar_carteiras(canal_carteira, msg_carteira, carteira)
            stats = dados.setdefault("stats", {})
            historicos = dados.setdefault("historico_partidas", {})
            for uid in map(str, r[1]):
                st = stats.get(uid)
                if st is not None:
                    chave = "v" if uid == vencedor else "d"
                    st[chave] = max(st.get(chave, 0) - 1, 0)
                historicos[uid] = [
                    item for item in historicos.get(uid, [])
                    if str(item.get("partida")) != str(sala)
                ]
            pontos = dados["pontos"].get(vencedor, 0) - 1
            if pontos > 0:
                dados["pontos"][vencedor] = pontos
            else:
                dados["pontos"].pop(vencedor, None)
            if int(sala) in dados["salas"]:
                dados["salas"].remove(int(sala))
            await salvar_ranking(canal, msg, dados)
        await reverter_ap_adm(it.guild, sala)
        e.title = "Resultado desfeito"
        e.add_field(name="Desfeito por", value=it.user.mention)
        await it.message.edit(embed=e, view=None)


async def registrar(it, vencedor, jogadores, premio_centavos=0):
    g = it.guild
    canal = await canal_historico(g)
    partida = ""
    async for msg in it.channel.history(limit=1, oldest_first=True):
        partida = msg.content.split("\n")[0]
    e = discord.Embed(title="Partida finalizada", description=partida, color=0xE5C07B,
                      timestamp=discord.utils.utcnow())
    e.add_field(name="Jogadores", value=" x ".join(p.mention for p in jogadores), inline=False)
    e.add_field(name="Vencedor", value=vencedor.mention)
    e.add_field(name="Prêmio creditado na carteira", value=formatar_reais_centavos(premio_centavos))
    e.add_field(name="Marcado por", value=it.user.mention)
    e.set_footer(text=f"sala {it.channel.id}")
    await canal.send(embed=e, view=Desfazer())


class Vencedor(discord.ui.View):
    def __init__(self, jogadores):
        super().__init__(timeout=120)
        for j in jogadores:
            botao = discord.ui.Button(label=j.display_name[:70], style=discord.ButtonStyle.success)
            botao.callback = self.marcar(j, jogadores)
            self.add_item(botao)

    def marcar(self, jogador, jogadores):
        async def clique(it: discord.Interaction):
            await it.response.defer()
            async with trava_rank:
                canal, msg, dados = await abrir_ranking(it.guild)
                if it.channel.id in dados["salas"]:
                    return await it.followup.send("Essa partida já tem vencedor.", ephemeral=True)
                chave = str(jogador.id)
                partes_topico = (it.channel.topic or "").split()
                valor_partida_centavos = int(partes_topico[2]) if len(partes_topico) >= 3 else 0
                premio_centavos = valor_partida_centavos * 2
                async with trava_carteira:
                    canal_carteira, msg_carteira, carteira = await abrir_carteiras(it.guild)
                    saldos = carteira.setdefault("saldos_centavos", {})
                    ja_creditado = any(
                        m.get("tipo") == "credito" and int(m.get("partida", 0)) == it.channel.id
                        for m in carteira.setdefault("movimentos", [])
                    )
                    if not ja_creditado:
                        saldos[chave] = int(saldos.get(chave, 0)) + premio_centavos
                        carteira["movimentos"].append({
                            "tipo": "credito", "usuario": chave, "valor_centavos": premio_centavos,
                            "descricao": f"Prêmio por vitória na partida {it.channel.id}",
                            "partida": it.channel.id, "quando": int(time.time())})
                        carteira["movimentos"] = carteira["movimentos"][-500:]
                        await salvar_carteiras(canal_carteira, msg_carteira, carteira)
                dados["pontos"][chave] = dados["pontos"].get(chave, 0) + 1
                dados["salas"].append(it.channel.id)
                dados.setdefault("resultados", {})[str(it.channel.id)] = [jogador.id, [p.id for p in jogadores], premio_centavos]
                stats = dados.setdefault("stats", {})
                historicos = dados.setdefault("historico_partidas", {})
                agora_registro = discord.utils.utcnow().isoformat()
                for p in jogadores:
                    st = stats.setdefault(str(p.id), {"v": 0, "d": 0})
                    venceu = p.id == jogador.id
                    st["v" if venceu else "d"] += 1
                    adversario = next((x.id for x in jogadores if x.id != p.id), None)
                    historicos.setdefault(str(p.id), []).append({
                        "partida": int(it.channel.id), "adversario": adversario,
                        "resultado": "vitoria" if venceu else "derrota",
                        "premio_centavos": int(premio_centavos) if venceu else 0,
                        "data": agora_registro,
                    })
                    historicos[str(p.id)] = historicos[str(p.id)][-100:]
                await salvar_ranking(canal, msg, dados)
            await registrar(it, jogador, jogadores, premio_centavos)
            await sem_travar(registrar_auditoria(
                it.guild, it.user, "registrou resultado da partida",
                f"partida={it.channel.id}; vencedor={jogador.id}; jogadores="
                f"{','.join(str(p.id) for p in jogadores)}; premio_centavos={premio_centavos}"
            ))
            partes_topico = (it.channel.topic or "").split()
            adm_id = partes_topico[3] if len(partes_topico) >= 4 else None
            valor_base_centavos = int(partes_topico[2]) if len(partes_topico) >= 3 else 0
            eh_adm_responsavel = len(partes_topico) >= 5 and partes_topico[4].split("|", 1)[0] == "adm"
            if adm_id and eh_adm_responsavel:
                await registrar_ap_adm(it.guild, adm_id, it.channel.id, valor_base_centavos)
            await it.channel.send(
                f"🏆 {jogador.mention} venceu, ganhou 1 ponto e recebeu **{formatar_reais_centavos(premio_centavos)}** na carteira!")
        return clique


class Ranking(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def top(self, it, n):
        await it.response.defer()
        _, _, dados = await abrir_ranking(it.guild)
        await it.message.edit(embed=embed_top(dados, n))

    @discord.ui.button(label="Top 10", style=discord.ButtonStyle.primary, custom_id="top10")
    async def t10(self, it, _):
        await self.top(it, 10)

    @discord.ui.button(label="Top 20", style=discord.ButtonStyle.primary, custom_id="top20")
    async def t20(self, it, _):
        await self.top(it, 20)

    @discord.ui.button(label="Top 50", style=discord.ButtonStyle.primary, custom_id="top50")
    async def t50(self, it, _):
        await self.top(it, 50)

    @discord.ui.button(label="Meu ranking", style=discord.ButtonStyle.success, custom_id="meu_rank")
    async def meu(self, it, _):
        await it.response.defer(ephemeral=True)
        _, _, dados = await abrir_ranking(it.guild)
        for i, (u, p) in enumerate(ordenar(dados), 1):
            if u == str(it.user.id):
                return await it.followup.send(f"Você está em **{i}º** com **{p}** vitória(s).", ephemeral=True)
        await it.followup.send("Você ainda não pontuou.", ephemeral=True)


async def painel_ranking(guild):
    canal = next((c for c in guild.text_channels if "ranking-geral" in c.name), None)
    if canal is None:
        canal = await guild.create_text_channel("🏆・ranking-geral", overwrites={
            guild.default_role: discord.PermissionOverwrite(send_messages=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)})
    _, _, dados = await abrir_ranking(guild)
    async for msg in canal.history(limit=10):
        if msg.author == guild.me and msg.embeds:
            titulo = msg.embeds[0].title or ""
            n = int(titulo.split()[-1]) if titulo.split()[-1:] in (["10"], ["20"], ["50"]) else 10
            return await msg.edit(embed=embed_top(dados, n))
    await canal.send(embed=embed_top(dados, 10), view=Ranking())


# ===== CONFIGURAÇÃO PIX E CONFIRMAÇÃO MANUAL =====
NOME_CANAL_PIX = "config-pix"


async def ler_config_pix(guild):
    canal = discord.utils.get(guild.text_channels, name=NOME_CANAL_PIX)
    if canal is None:
        return ""
    async for mensagem in canal.history(limit=20):
        if mensagem.author == guild.me and mensagem.attachments:
            try:
                dados = json.loads(await mensagem.attachments[0].read())
                return str(dados.get("chave_pix", "")).strip()
            except (ValueError, TypeError, json.JSONDecodeError):
                return ""
    return ""


async def salvar_config_pix(guild, chave):
    canal = await canal_config_pix(guild)
    bruto = json.dumps({"chave_pix": chave}, ensure_ascii=False).encode("utf-8")
    arquivo = discord.File(io.BytesIO(bruto), filename="config-pix.json")
    async for mensagem in canal.history(limit=20):
        if mensagem.author == guild.me and mensagem.attachments:
            await mensagem.edit(attachments=[arquivo])
            return
    await canal.send(file=arquivo)


async def canal_config_pix(guild):
    canal = discord.utils.get(guild.text_channels, name=NOME_CANAL_PIX)
    if canal:
        return canal
    privado = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                          read_message_history=True, attach_files=True)
    perms = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: privado,
    }
    dono = guild.get_member(guild.owner_id)
    if dono:
        perms[dono] = privado
    cargo = discord.utils.get(guild.roles, name=CARGO_LIDER)
    if cargo:
        perms[cargo] = privado
    canal = await guild.create_text_channel(
        NOME_CANAL_PIX, overwrites=perms,
        topic="Configuração privada da chave Pix — acesso exclusivo ao dono e Sub dono.")
    await canal.send(
        "🔐 **CONFIGURAÇÃO PIX**\n"
        "Use o botão abaixo para cadastrar ou trocar a chave Pix. "
        "A chave será enviada somente nas salas privadas das partidas.\n\n"
        "⚠️ Os pagamentos são conferidos manualmente; o bot não consulta o banco.",
        view=ConfigPixView())
    return canal


class ModalChavePix(discord.ui.Modal, title="Configurar chave Pix"):
    chave = discord.ui.TextInput(
        label="Chave Pix", placeholder="CPF, CNPJ, e-mail, telefone ou chave aleatória",
        min_length=1, max_length=150)

    async def on_submit(self, it: discord.Interaction):
        if not da_equipe(it.user):
            return await it.response.send_message("Somente o dono e o Sub dono podem alterar a chave.", ephemeral=True)
        await salvar_config_pix(it.guild, self.chave.value.strip())
        await it.response.send_message("✅ Chave Pix salva com segurança no canal privado.", ephemeral=True)


class ConfigPixView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Cadastrar / trocar chave Pix", emoji="🔑", style=discord.ButtonStyle.primary,
                       custom_id="pix:configurar")
    async def configurar(self, it: discord.Interaction, _):
        if not da_equipe(it.user):
            return await it.response.send_message("Somente o dono e o Sub dono podem alterar a chave.", ephemeral=True)
        await it.response.send_modal(ModalChavePix())


class ConfirmarPagamentoView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Confirmar recebimento dos 2 pagamentos", emoji="✅",
                       style=discord.ButtonStyle.success, custom_id="pix:confirmar_partida")
    async def confirmar(self, it: discord.Interaction, _):
        if not da_equipe(it.user):
            return await it.response.send_message(
                "🔒 Somente o dono e o Sub dono podem confirmar os pagamentos.", ephemeral=True)
        msg = it.message
        if not msg.embeds or msg.embeds[0].footer.text.endswith("|pago"):
            return await it.response.send_message("Esta partida já foi confirmada.", ephemeral=True)
        e = msg.embeds[0]
        e.color = 0x2ECC71
        e.add_field(name="Status", value=f"✅ Pagamentos confirmados por {it.user.mention}", inline=False)
        e.set_footer(text=(e.footer.text.rsplit("|", 1)[0] + "|pago") if e.footer.text else "pix|pago")
        await msg.edit(embed=e, view=None)
        # Marca a sala como paga; o botão de envio do ID/senha só libera após esta etapa.
        topico = it.channel.topic or ""
        if "|pago" not in topico:
            await it.channel.edit(topic=f"{topico}|pago")
        await it.response.send_message("✅ Pagamentos desta partida confirmados.", ephemeral=True)
        ids_jogadores = (it.channel.topic or "").split()[:2]
        mencoes_jogadores = " ".join(f"<@{uid}>" for uid in ids_jogadores if uid.isdigit())
        await it.channel.send(
            "✅ **Os pagamentos foram conferidos pelo dono/Sub dono.** "
            "Agora o ADM pode enviar o ID e a senha da sala!\n\n"
            f"{mencoes_jogadores} — Se houver suspeita de hack, xit ou outra irregularidade, "
            "use o comando **`/meet`** para solicitar uma verificação de tela pelo Google Meet. "
            "A reunião será exclusiva desta partida."
        )


async def enviar_cobranca_pix(canal, guild, jogadores, valor_partida_centavos, taxa_centavos, adm_id):
    chave = await ler_config_pix(guild)
    e = discord.Embed(title="💠 PAGAMENTO DA PARTIDA", color=0xE5C07B)
    por_jogador = int(valor_partida_centavos) + int(taxa_centavos)
    e.description = (
        f"**Jogadores:** {jogadores[0].mention} × {jogadores[1].mention}\n"
        f"**Valor por jogador:** {formatar_reais_centavos(por_jogador)}\n"
        f"**Total dos dois:** {formatar_reais_centavos(por_jogador * 2)}\n\n"
        f"**Chave Pix:**\n`{chave or 'CHAVE AINDA NÃO CONFIGURADA — avisar a administração'}`\n\n"
        "1. Cada jogador realiza seu pagamento.\n"
        "2. Envie os comprovantes nesta sala.\n"
        "3. Aguarde o dono ou Sub dono conferir os dois pagamentos."
    )
    e.set_footer(text=f"pix|{jogadores[0].id}|{jogadores[1].id}|{adm_id}|pendente")
    mencoes = f"<@{guild.owner_id}>"
    cargo = discord.utils.get(guild.roles, name=CARGO_LIDER)
    if cargo:
        mencoes += f" {cargo.mention}"
    await canal.send(
        content=f"{jogadores[0].mention} {jogadores[1].mention} {mencoes} — pagamentos aguardando conferência.",
        embed=e, view=ConfirmarPagamentoView())


class ConfirmarPartidaView(discord.ui.View):
    """Confirmação dos dois jogadores antes da cobrança Pix e antes do ID/senha."""
    def __init__(self, confirmados=()):
        super().__init__(timeout=None)
        self.confirmados = list(confirmados)
        self.confirmar.label = f"💠 Confirmar partida ({len(self.confirmados)}/2)"
        self.confirmar.disabled = len(self.confirmados) >= 2

    @discord.ui.button(label="💠 Confirmar partida (0/2)", style=discord.ButtonStyle.primary,
                       custom_id="pix:confirmar_partida_jogadores")
    async def confirmar(self, it: discord.Interaction, _):
        jogadores = [int(x) for x in (it.channel.topic or "").split()[:2]]
        if it.user.id not in jogadores:
            return await it.response.send_message("Somente os dois jogadores desta sala podem confirmar.", ephemeral=True)
        msg = await it.channel.fetch_message(it.message.id)
        e = msg.embeds[0] if msg.embeds else discord.Embed(title="Confirmação da partida")
        rodape = e.footer.text or "prepix|"
        confirmados = rodape.split("|", 1)[1].split() if "|" in rodape else []
        if str(it.user.id) in confirmados:
            return await it.response.send_message("Você já confirmou esta partida.", ephemeral=True)
        confirmados.append(str(it.user.id))
        e.set_footer(text="prepix|" + " ".join(confirmados))
        await msg.edit(embed=e, view=ConfirmarPartidaView(confirmados))
        await it.response.send_message(f"Confirmação registrada ({len(confirmados)}/2).", ephemeral=True)
        if len(confirmados) == 2:
            ids = [int(x) for x in (it.channel.topic or "").split()[:2]]
            membros = [it.guild.get_member(uid) for uid in ids]
            partes = (it.channel.topic or "").split()
            valor_base = int(partes[2]) if len(partes) > 2 else 0
            taxa = taxa_para_centavos(valor_base)
            if len(membros) == 2 and all(membros):
                await it.channel.send("✅ Os dois jogadores confirmaram. Realizem o Pix abaixo antes do ADM enviar ID e senha.")
                await enviar_cobranca_pix(it.channel, it.guild, membros, valor_base, taxa, 0)
            else:
                await it.channel.send("⚠️ Não consegui identificar os dois jogadores para gerar a cobrança. Avise a administração.")


class DadosSala(discord.ui.Modal, title="Sala do Free Fire"):
    sala_id = discord.ui.TextInput(label="ID da sala", max_length=20)
    senha = discord.ui.TextInput(label="Senha", max_length=20)

    async def on_submit(self, it: discord.Interaction):
        e = discord.Embed(title="🎮 Sala liberada", color=0xE5C07B)
        e.add_field(name="ID", value=self.sala_id.value)
        e.add_field(name="Senha", value=self.senha.value)
        jogadores = []
        async for msg in it.channel.history(limit=1, oldest_first=True):
            jogadores = msg.raw_mentions
        e.set_footer(text=f"{' '.join(map(str, jogadores))};{it.user.id};")
        aviso = " ".join(f"<@{i}>" for i in jogadores)
        await it.response.send_message(
            f"{aviso}\n\n**AÇÃO DOS JOGADORES:** os dois devem tocar em **✅ Confirmar partida (0/2)** abaixo. "
            "Quando os dois confirmarem, a cobrança Pix e a chave serão enviadas nesta sala.",
            embed=e, view=IniciarSala())


class IniciarSala(discord.ui.View):
    def __init__(self, total=0):
        super().__init__(timeout=None)
        self.iniciar.label = f"🚀 Iniciar sala ({total}/2)"
        self.iniciar.disabled = total >= 2

    @discord.ui.button(label="🚀 Iniciar sala (0/2)", style=discord.ButtonStyle.success, custom_id="iniciar")
    async def iniciar(self, it: discord.Interaction, _):
        await it.response.defer()
        async with trava:
            msg = await it.channel.fetch_message(it.message.id)
            e = msg.embeds[0]
            jogadores, adm, prontos = e.footer.text.split(";")
            prontos = prontos.split()
            eu = str(it.user.id)
            if eu not in jogadores.split():
                return await it.followup.send("Só os jogadores da partida.", ephemeral=True)
            if eu in prontos:
                return await it.followup.send("Você já confirmou.", ephemeral=True)
            prontos.append(eu)
            e.set_footer(text=f"{jogadores};{adm};{' '.join(prontos)}")
            await msg.edit(embed=e, view=IniciarSala(len(prontos)))
        if len(prontos) == 2:
            await it.channel.send(f"<@{adm}> os dois jogadores confirmaram o início. A partida pode começar!")


class Cancelar(discord.ui.Modal, title="Cancelar partida"):
    motivo = discord.ui.TextInput(label="Motivo (W.O., queda, desistência...)", max_length=200)

    async def on_submit(self, it: discord.Interaction):
        await it.response.defer()
        _, _, dados = await abrir_ranking(it.guild)
        if it.channel.id in dados["salas"]:
            return await it.followup.send("Já tem vencedor. Desfaça no histórico antes.", ephemeral=True)
        e = discord.Embed(title="Partida cancelada", color=0xC23F3F, timestamp=discord.utils.utcnow())
        ids = (it.channel.topic or "").split()[:2]
        e.add_field(name="Jogadores", value=" x ".join(f"<@{i}>" for i in ids) or "—", inline=False)
        e.add_field(name="Motivo", value=self.motivo.value, inline=False)
        e.add_field(name="Cancelada por", value=it.user.mention)
        await (await canal_historico(it.guild)).send(embed=e)
        await it.channel.delete()


class FecharSala(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Enviar ID e senha", style=discord.ButtonStyle.success, custom_id="dados_sala")
    async def dados(self, it: discord.Interaction, _):
        if not da_equipe(it.user) and not discord.utils.get(it.user.roles, name=CARGO_ADM):
            return await it.response.send_message("Só a equipe pode enviar.", ephemeral=True)
        if "|pago" not in (it.channel.topic or ""):
            return await it.response.send_message("🔒 O ID e a senha só podem ser enviados depois que o dono ou Sub dono confirmar os dois pagamentos.", ephemeral=True)
        await it.response.send_modal(DadosSala())

    @discord.ui.button(label="Definir vencedor", emoji="🏆", style=discord.ButtonStyle.primary, custom_id="vencedor")
    async def vencedor(self, it: discord.Interaction, _):
        if not da_equipe(it.user) and not discord.utils.get(it.user.roles, name=CARGO_ADM):
            return await it.response.send_message("Só a equipe.", ephemeral=True)
        jogadores = []
        async for msg in it.channel.history(limit=1, oldest_first=True):
            jogadores = [m for m in (it.guild.get_member(i) for i in msg.raw_mentions) if m]
        await it.response.send_message("Quem venceu?", view=Vencedor(jogadores), ephemeral=True)

    @discord.ui.button(label="Cancelar partida", style=discord.ButtonStyle.secondary, custom_id="cancelar")
    async def cancelar(self, it: discord.Interaction, _):
        if not da_equipe(it.user) and not discord.utils.get(it.user.roles, name=CARGO_ADM):
            return await it.response.send_message("Só a equipe.", ephemeral=True)
        await it.response.send_modal(Cancelar())

    @discord.ui.button(label="Fechar sala", style=discord.ButtonStyle.danger, custom_id="fechar")
    async def fechar(self, it: discord.Interaction, _):
        if not da_equipe(it.user) and not discord.utils.get(it.user.roles, name=CARGO_ADM):
            return await it.response.send_message("Só um líder pode fechar.", ephemeral=True)
        await it.response.send_message("Fechando...")
        await it.channel.delete()


AGUARDANDO_ADM = ("⏳ **Aguardando um ADM aceitar a partida...** "
                  "Assim que um ADM aceitar, ele avisa aqui que vai organizá-la.")


async def criar_sala(guild, jogadores, titulo, valor_partida_centavos=0):
    categoria = discord.utils.get(guild.categories, name=CATEGORIA_SALAS)
    if categoria is None:
        categoria = await guild.create_category(CATEGORIA_SALAS)
    acesso = discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True,
                                         read_message_history=True)
    perms = {guild.default_role: discord.PermissionOverwrite(view_channel=False), guild.me: acesso}
    for membro in jogadores:
        perms[membro] = acesso
    dono = guild.get_member(guild.owner_id)
    if dono:
        perms[dono] = acesso
    cargo_lider = discord.utils.get(guild.roles, name=CARGO_LIDER)
    if cargo_lider:
        perms[cargo_lider] = acesso
    sala = await guild.create_text_channel(
        f"sala-{random.randint(1000, 9999)}", category=categoria, overwrites=perms,
        topic=" ".join([str(j.id) for j in jogadores] + [str(int(valor_partida_centavos))]))
    await sala.send(
        f"**{titulo}**\n{jogadores[0].mention} x {jogadores[1].mention}\n"
        "💠 **Etapa 1 — confirmação e pagamento:** os dois jogadores devem confirmar abaixo. "
        "Depois, realizem o Pix e enviem os comprovantes nesta sala. O ADM só poderá enviar ID e senha após a conferência do dono/Sub dono.",
        view=ConfirmarPartidaView())
    await sala.send("🛠️ **Ações da equipe** — após a liberação do pagamento, use os botões abaixo.", view=FecharSala())
    await sala.send(AGUARDANDO_ADM)
    return sala


async def canal_equipe(guild, nome):
    canal = discord.utils.get(guild.text_channels, name=nome)
    if canal:
        return canal
    ver = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False)
    perms = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
             guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)}
    _, adms = await ler_estado(guild)
    for cargo_nome, pode in ((CARGO_LIDER, True), (CARGO_ADM, adms)):
        cargo = discord.utils.get(guild.roles, name=cargo_nome)
        if cargo and pode and (cargo_nome == CARGO_LIDER or nome != "espera"):
            perms[cargo] = ver
    return await guild.create_text_channel(nome, overwrites=perms)


async def acesso_espera(membro, pode):
    if da_equipe(membro):
        return
    canal = await canal_equipe(membro.guild, "espera")
    ver = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False)
    await canal.set_permissions(membro, overwrite=ver if pode else None)


async def ajustar_acesso(guild, adms):
    cargo = discord.utils.get(guild.roles, name=CARGO_ADM)
    if not cargo:
        return
    painel = await painel_disponiveis(guild)
    await painel.channel.set_permissions(cargo, view_channel=adms, read_message_history=adms, send_messages=False)
    await (await canal_equipe(guild, "espera")).set_permissions(cargo, overwrite=None)
    livres = ids_disponiveis(painel)
    for membro in cargo.members:
        await acesso_espera(membro, adms and membro.id in livres)


def embed_disponiveis(ids):
    lista = "\n".join(f"<@{i}>" for i in ids) or "Ninguém disponível."
    return discord.Embed(title="ADMs disponíveis", description=lista, color=0xE5C07B)


def ids_disponiveis(msg):
    return [int(i) for i in re.findall(r"<@!?(\d+)>", msg.embeds[0].description)]


async def painel_disponiveis(guild):
    canal = await canal_equipe(guild, "adms")
    async for msg in canal.history(limit=20):
        if msg.author == guild.me and msg.embeds and msg.embeds[0].title == "ADMs disponíveis":
            return msg
    return await canal.send(embed=embed_disponiveis([]), view=Disponibilidade())


async def motivo_bloqueio(membro):
    nos, adms = await ler_estado(membro.guild)
    eh_nos = da_equipe(membro)
    eh_adm = discord.utils.get(membro.roles, name=CARGO_ADM) is not None
    if (eh_nos and nos) or (eh_adm and adms):
        return None
    if eh_nos:
        return "Vocês estão desativados. É necessário ativar no canal controle."
    return "Os ADM estão desativados."


class Disponibilidade(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def mudar(self, it, entrar):
        await it.response.defer(ephemeral=True)
        if entrar:
            motivo = await motivo_bloqueio(it.user)
            if motivo:
                return await it.followup.send(motivo, ephemeral=True)
        async with trava:
            msg = await it.channel.fetch_message(it.message.id)
            ids = [i for i in ids_disponiveis(msg) if i != it.user.id]
            if entrar:
                ids.append(it.user.id)
            await msg.edit(embed=embed_disponiveis(ids))
        await acesso_espera(it.user, entrar)
        if entrar:
            espera = await canal_equipe(it.guild, "espera")
            await it.followup.send(
                f"🎉 Parabéns! Agora você está disponível para atender.\n"
                f"1. Vá para {espera.mention} e aguarde um pedido.\n"
                "2. Toque em **Atender** para entrar na sala.\n"
                "3. Quando terminar o seu turno, volte aqui e toque em **Sair da fila**.", ephemeral=True)

    @discord.ui.button(label="Entrar na fila", style=discord.ButtonStyle.success, custom_id="adm_entrar")
    async def entrar_fila(self, it, _):
        await self.mudar(it, True)

    @discord.ui.button(label="Sair da fila", style=discord.ButtonStyle.danger, custom_id="adm_sair")
    async def sair_fila(self, it, _):
        await self.mudar(it, False)


class Atender(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Atender", style=discord.ButtonStyle.primary, custom_id="atender")
    async def atender(self, it: discord.Interaction, _):
        await it.response.defer(ephemeral=True)
        motivo = await motivo_bloqueio(it.user)
        if motivo:
            return await it.followup.send(motivo, ephemeral=True)
        if not da_equipe(it.user) and it.user.id not in ids_disponiveis(await painel_disponiveis(it.guild)):
            return await it.followup.send("Clique em Entrar na fila no canal adms.", ephemeral=True)
        async with trava:
            try:
                msg = await it.channel.fetch_message(it.message.id)
            except discord.NotFound:
                return await it.followup.send("Essa partida já foi puxada.", ephemeral=True)
            e = msg.embeds[0]
            *ids, sala_id = [int(i) for i in e.footer.text.split()]
            sala = it.guild.get_channel(sala_id)
            if sala is None:
                await msg.delete()
                return await it.followup.send("Essa sala já foi fechada.", ephemeral=True)
            jogadores = [it.guild.get_member(i) for i in ids]
            if None in jogadores:
                await msg.delete()
                return await it.followup.send("Um jogador saiu do servidor.", ephemeral=True)
            if it.user in jogadores:
                return await it.followup.send("Você está nessa partida.", ephemeral=True)
            await sala.set_permissions(it.user, view_channel=True, send_messages=True, attach_files=True)
            partes_topico = (sala.topic or "").split()
            if len(partes_topico) >= 3:
                # Guarda o responsável pela sala sem alterar os IDs dos jogadores nem o valor AP.
                eh_adm = discord.utils.get(it.user.roles, name=CARGO_ADM) is not None
                novo_topico = " ".join(partes_topico[:3] + [str(it.user.id), "adm" if eh_adm else "equipe"])
                await sala.edit(topic=novo_topico)
            await sala.send(f"✅ {it.user.mention} vai organizar a partida.")
            await msg.delete()
        try:                                   # limpa o aviso de espera da sala
            async for m in sala.history(limit=30):
                if m.author == it.guild.me and m.content == AGUARDANDO_ADM:
                    await m.delete()
                    break
        except discord.HTTPException:
            pass
        await it.followup.send(f"Você entrou em {sala.mention}", ephemeral=True)


def valor_para_centavos(valor):
    # Aceita tanto "R$ 0,10" quanto o campo combinado "R$ 0,10 + R$ 0,05 taxa".
    encontrado = re.search(r"(\d+)[,.](\d{1,2})", str(valor))
    if not encontrado:
        raise ValueError(f"Valor de fila inválido: {valor!r}")
    reais_inteiros = int(encontrado.group(1))
    centavos = int((encontrado.group(2) + "00")[:2])
    return reais_inteiros * 100 + centavos


def taxa_para_centavos(valor_centavos):
    # Progressão de R$ 0,05 a cada R$ 0,10; a partir de R$ 1,00, taxa fixa de R$ 0,50.
    if valor_centavos >= 100:
        return 50
    return (valor_centavos // 10) * 5


def formatar_reais_centavos(valor_centavos):
    valor_centavos = max(0, int(valor_centavos))
    return f"R$ {valor_centavos // 100},{valor_centavos % 100:02d}"


def montar_embed(formato, valor, jogadores="Nenhum jogador na fila."):
    e = discord.Embed(title=formato, color=0xE5C07B)
    for g in bot.guilds:
        if g.icon:
            e.set_thumbnail(url=g.icon.url)
    valor_centavos = valor_para_centavos(valor)
    taxa_centavos = taxa_para_centavos(valor_centavos)
    e.add_field(name="Formato", value=formato, inline=False)
    e.add_field(
        name="Valor",
        value=f"{formatar_reais_centavos(valor_centavos)} + {formatar_reais_centavos(taxa_centavos)} taxa",
        inline=False)
    e.add_field(name="Jogadores", value=jogadores, inline=False)
    return e


def eh_gelo(formato):
    return re.match(r"\dv\d (mobile|misto|emulador)", formato.lower()) is not None


def modos(formato):
    return ("Gelo Infinito", "Gelo Normal") if eh_gelo(formato) else ("SÓ CAPA", "NORMAL")


def tem_sala(guild, uid):
    return any(c.name.startswith("sala-") and str(uid) in (c.topic or "").split()
               for c in guild.text_channels)


class Painel(discord.ui.View):
    def __init__(self, formato=""):
        super().__init__(timeout=None)
        if eh_gelo(formato):
            self.so_capa.label, self.normal.label = modos(formato)
            self.so_capa.emoji, self.normal.emoji = "❄️", "🧊"
            self.so_capa.style = discord.ButtonStyle.secondary

    async def entrar(self, it: discord.Interaction, modo):
        try:
            _, _, cfg_org = await abrir_dados_org(it.guild)
            if cfg_org.get("manutencao", {}).get("ativa", False):
                return await it.response.send_message(
                    "🛠️ Estamos em manutenção e as novas partidas estão temporariamente pausadas. Tente novamente mais tarde.",
                    ephemeral=True)
        except DadosCorrompidos:
            return await it.response.send_message("⚠️ Sistema temporariamente indisponível. A equipe foi avisada.", ephemeral=True)
        await it.response.defer()
        async with trava:
            # Um jogador só pode ocupar uma fila por vez, mesmo em painéis/valores diferentes.
            outra_fila = next(
                ((mid, item) for mid, item in filas.items()
                 if mid != it.message.id and item[0] == it.user.id),
                None,
            )
            if outra_fila:
                return await it.followup.send(
                    "Você já está aguardando em outra fila. Saia dela antes de escolher outro valor ou modo.",
                    ephemeral=True,
                )
            campos = it.message.embeds[0].fields
            formato, valor = campos[0].value, campos[1].value
            espera = filas.get(it.message.id)
            if tem_sala(it.guild, it.user.id):
                return await it.followup.send("Termine sua partida aberta primeiro.", ephemeral=True)
            if espera and espera[0] != it.user.id and tem_sala(it.guild, espera[0]):
                filas.pop(it.message.id)
                espera = None

            if espera and espera[0] == it.user.id and espera[1] == modo:
                return await it.followup.send("Você já está na fila.", ephemeral=True)

            # entra na fila se estiver vazia ou se o modo for diferente
            if not espera or espera[1] != modo:
                if espera and espera[0] != it.user.id:
                    return await it.followup.send(f"A fila está em {espera[1]}.", ephemeral=True)
                filas[it.message.id] = (it.user.id, modo)
                return await it.message.edit(
                    embed=montar_embed(formato, valor, f"{modo} | {it.user.mention}"))

            adversario = it.guild.get_member(espera[0])
            if adversario is None:
                filas[it.message.id] = (it.user.id, modo)
                return await it.message.edit(
                    embed=montar_embed(formato, valor, f"{modo} | {it.user.mention}"))

            espera_canal = await canal_equipe(it.guild, "espera")
            valor_centavos = valor_para_centavos(valor)
            taxa_centavos = taxa_para_centavos(valor_centavos)
            e = discord.Embed(
                title=f"{formato} • {modo} • {formatar_reais_centavos(valor_centavos)} + "
                      f"{formatar_reais_centavos(taxa_centavos)} taxa",
                description=f"{adversario.mention} x {it.user.mention}", color=0xE5C07B)
            sala = await criar_sala(it.guild, [adversario, it.user], e.title, valor_centavos)
            e.set_footer(text=f"{adversario.id} {it.user.id} {sala.id}")
            livres = ids_disponiveis(await painel_disponiveis(it.guild))
            nos, adms = await ler_estado(it.guild)
            avisar = [it.guild.owner_id]
            cargo = discord.utils.get(it.guild.roles, name=CARGO_LIDER)
            avisar += [m.id for m in cargo.members] if cargo else []
            avisar += livres if adms else []
            await espera_canal.send(" ".join(f"<@{i}>" for i in dict.fromkeys(avisar)), embed=e, view=Atender())
            del filas[it.message.id]
            await it.message.edit(embed=montar_embed(formato, valor))
            await it.followup.send(f"Partida formada! Entre em {sala.mention} e aguarde um ADM.", ephemeral=True)

    @discord.ui.button(label="SÓ CAPA", emoji="🪖", style=discord.ButtonStyle.danger, custom_id="capa")
    async def so_capa(self, it, _):
        await self.entrar(it, modos(it.message.embeds[0].fields[0].value)[0])

    @discord.ui.button(label="NORMAL", style=discord.ButtonStyle.secondary, custom_id="normal")
    async def normal(self, it, _):
        await self.entrar(it, modos(it.message.embeds[0].fields[0].value)[1])

    @discord.ui.button(label="Sair", style=discord.ButtonStyle.danger, custom_id="sair")
    async def sair(self, it: discord.Interaction, _):
        await it.response.defer()
        async with trava:
            espera = filas.get(it.message.id)
            if not espera or espera[0] != it.user.id:
                return await it.followup.send("Você não está nessa fila.", ephemeral=True)
            del filas[it.message.id]
            campos = it.message.embeds[0].fields
            await it.message.edit(embed=montar_embed(campos[0].value, campos[1].value))


def da_equipe(m):
    return m.id == m.guild.owner_id or discord.utils.get(m.roles, name=CARGO_LIDER) is not None


# o estado fica salvo na própria mensagem, então vale em qualquer celular
def embed_controle(nos, adms):
    e = discord.Embed(title="Controle das filas", color=0xE5C07B)
    e.add_field(name="Dono e Sub dono", value="✅ Ativado" if nos else "❌ Desativado")
    e.add_field(name="ADM", value="✅ Ativado" if adms else "❌ Desativado")
    return e


def estado_de(msg):
    return tuple(c.value.startswith("✅") for c in msg.embeds[0].fields)


async def painel_controle(guild):
    canal = discord.utils.get(guild.text_channels, name="controle")
    if canal is None:
        ver = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
        perms = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                 guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)}
        cargo = discord.utils.get(guild.roles, name=CARGO_LIDER)
        if cargo:
            perms[cargo] = ver
        canal = await guild.create_text_channel("controle", overwrites=perms)
    async for msg in canal.history(limit=20):
        if msg.author == guild.me and msg.embeds and msg.embeds[0].title == "Controle das filas":
            return msg
    return await canal.send(embed=embed_controle(True, True), view=Controle())


async def ler_estado(guild):
    return estado_de(await painel_controle(guild))


class Controle(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def alternar(self, it, indice):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
        estado = list(estado_de(it.message))
        estado[indice] = not estado[indice]
        if not any(estado):
            return await it.response.send_message("Deixe pelo menos um ativado.", ephemeral=True)
        await it.response.edit_message(embed=embed_controle(*estado))
        await ajustar_acesso(it.guild, estado[1])

    @discord.ui.button(label="Ligar/desligar nós", style=discord.ButtonStyle.primary, custom_id="ctl_nos")
    async def nos(self, it, _):
        await self.alternar(it, 0)

    @discord.ui.button(label="Ligar/desligar ADM", style=discord.ButtonStyle.secondary, custom_id="ctl_adm")
    async def adm(self, it, _):
        await self.alternar(it, 1)


async def status(guild, online):
    canal = next((c for c in guild.text_channels if "status-bot" in c.name), None)
    if canal is None:
        canal = await guild.create_text_channel("🤖・status-bot", overwrites={
            guild.default_role: discord.PermissionOverwrite(send_messages=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)})
    if canal.name != "🤖・status-bot":
        await canal.edit(name="🤖・status-bot")
    agora = int(discord.utils.utcnow().timestamp())
    texto = (f"🟢 **Bot online**\nÚltimo sinal: <t:{agora}:R>\nSe o sinal tiver mais de 3 minutos, o bot caiu."
             if online else f"🔴 **Bot offline** desde <t:{agora}:f>\nNão clique nos botões agora.")
    async for msg in canal.history(limit=5):
        if msg.author == guild.me:
            return await msg.edit(content=texto)
    await canal.send(texto)


@tasks.loop(seconds=60)
async def sinal():
    for g in bot.guilds:
        await status(g, True)


TEXTO_VAGA = ("Quer fazer parte da equipe da **Org X1 BR**? Como ADM você organiza as partidas, "
              "ajuda os jogadores e cresce junto com a org.\n\n"
              "**Como funciona:** envie seus dados básicos e aguarde a aprovação manual "
              "do dono ou Sub dono. Não solicitamos CPF nem data de nascimento.")


class Formulario(discord.ui.Modal, title="Candidatura para ADM"):
    nome = discord.ui.TextInput(label="Como podemos te chamar?", max_length=60)
    horarios = discord.ui.TextInput(label="Dias e horários disponíveis", max_length=200)
    experiencia = discord.ui.TextInput(
        label="Já foi ADM? Por que quer entrar?",
        style=discord.TextStyle.paragraph, max_length=900)

    async def on_submit(self, it: discord.Interaction):
        await it.response.defer(ephemeral=True)
        g = it.guild
        nome_canal = f"candidato-{it.user.id}"
        if discord.utils.get(g.text_channels, name=nome_canal):
            return await it.followup.send("Você já tem um pedido aberto.", ephemeral=True)
        ver = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, attach_files=True, read_message_history=True)
        perms = {
            g.default_role: discord.PermissionOverwrite(view_channel=False),
            g.me: ver, it.user: ver
        }
        cargo = discord.utils.get(g.roles, name=CARGO_LIDER)
        if cargo:
            perms[cargo] = ver
        canal = await g.create_text_channel(nome_canal, overwrites=perms)
        e = discord.Embed(
            title="Candidatura para ADM", description=it.user.mention, color=0xE5C07B)
        e.add_field(name=self.nome.label, value=self.nome.value, inline=False)
        e.add_field(name=self.horarios.label, value=self.horarios.value, inline=False)
        e.add_field(name=self.experiencia.label, value=self.experiencia.value, inline=False)
        e.set_footer(text=str(it.user.id))
        await canal.send("Aguarde a análise manual do dono ou Sub dono.", embed=e, view=Analise())
        await it.followup.send(f"Pedido enviado: {canal.mention}", ephemeral=True)


class Vaga(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Tenho interesse", emoji="💼", style=discord.ButtonStyle.success, custom_id="vaga")
    async def interesse(self, it, _):
        await it.response.send_modal(Formulario())


class Ciente(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Entendi, fechar", style=discord.ButtonStyle.secondary, custom_id="ciente")
    async def ok(self, it, _):
        await it.response.defer()
        await it.channel.delete()


class Analise(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def decidir(self, it, aprovado):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
        await it.response.defer()
        membro = it.guild.get_member(int(it.message.embeds[0].footer.text))
        cargo = discord.utils.get(it.guild.roles, name=CARGO_ADM)
        if aprovado and membro is None:
            return await it.followup.send("Candidato não encontrado. Ele precisa continuar no servidor.", ephemeral=True)
        if aprovado:
            if cargo is None:
                cargo = await it.guild.create_role(name=CARGO_ADM, reason="Cargo da equipe ADM")
            await membro.add_roles(cargo)
            canal_adm = await criar_canal_financeiro_adm(it.guild, membro)
            _, _, financeiro = await abrir_financeiro_adm(it.guild)
            horario = financeiro.get("config", {}).get("horario", "20:00")
            texto = (
                "✅ **Você foi aprovado como ADM da organização!**\n\n"
                "• A conta utilizada para organizar as partidas será a conta da organização.\n"
                f"• Todos os APs concluídos que você puxar serão contabilizados e pagos no horário configurado: **{horario} (Brasília)**.\n"
                "• O histórico e os valores ficam no seu canal financeiro privado.\n"
                f"• Acesse {canal_adm.mention} para acompanhar suas partidas e pagamentos."
            )
        else:
            texto = "❌ Seu pedido de ADM não foi aprovado."
        dono_id = int(it.message.embeds[0].footer.text)
        await it.message.delete()  # apaga os dados pessoais
        await it.channel.send(f"<@{dono_id}> {texto}", view=Ciente())
        if membro:
            try:
                await membro.send(texto)
            except discord.Forbidden:
                pass

    @discord.ui.button(label="Aprovar", style=discord.ButtonStyle.success, custom_id="adm_sim")
    async def sim(self, it, _):
        await self.decidir(it, True)

    @discord.ui.button(label="Recusar", style=discord.ButtonStyle.danger, custom_id="adm_nao")
    async def nao(self, it, _):
        await self.decidir(it, False)


async def painel_vaga(guild):
    canal = next((c for c in guild.text_channels if "seja-adm" in c.name), None)
    if canal is None:
        return
    async for msg in canal.history(limit=20):
        if msg.author == guild.me:
            return
    await canal.send(embed=discord.Embed(title="💼 Seja ADM", description=TEXTO_VAGA, color=0xE5C07B), view=Vaga())


class FecharTicket(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Fechar ticket", style=discord.ButtonStyle.danger, custom_id="fechar_ticket")
    async def fechar(self, it, _):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono podem fechar.", ephemeral=True)
        await it.response.defer()
        await it.channel.delete()


class Ticket(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Abrir ticket", emoji="🎟️", style=discord.ButtonStyle.success, custom_id="abrir_ticket")
    async def abrir(self, it, _):
        await it.response.defer(ephemeral=True)
        g = it.guild
        nome = f"ticket-{it.user.id}"
        aberto = discord.utils.get(g.text_channels, name=nome)
        if aberto:
            return await it.followup.send(f"Você já tem um ticket: {aberto.mention}", ephemeral=True)
        ver = discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True,
                                          read_message_history=True)
        perms = {g.default_role: discord.PermissionOverwrite(view_channel=False), g.me: ver, it.user: ver}
        cargo = discord.utils.get(g.roles, name=CARGO_LIDER)
        if cargo:
            perms[cargo] = ver
        canal = await g.create_text_channel(nome, overwrites=perms)
        await canal.send(f"{it.user.mention} <@{g.owner_id}>, explique o que aconteceu e envie o print se tiver.",
                         view=FecharTicket())
        await it.followup.send(f"Ticket criado: {canal.mention}", ephemeral=True)


COMO = ("1. Escolha o canal do modo que quer jogar.\n"
        "2. No painel do valor, toque no tipo de partida.\n"
        "3. Com dois jogadores, entre na sala criada e ambos toquem em **💠 Confirmar partida**.\n"
        "4. Realizem o Pix, enviem os comprovantes e aguardem o dono/Sub dono confirmar o pagamento.\n"
        "5. Só depois da confirmação o ADM envia ID e senha; então use **🚀 Iniciar sala**.\n"
        "6. No fim, o ADM marca o vencedor no ranking.\n\n"
        "Não é necessária aprovação de idade para jogar. Problema na partida? Abra um ticket.")


async def postar(guild, parte, embed, view=None):
    canal = next((c for c in guild.text_channels if parte in c.name), None)
    if canal is None:
        return
    async for msg in canal.history(limit=20):
        if msg.author == guild.me:
            return
    if view:
        await canal.send(embed=embed, view=view)
    else:
        await canal.send(embed=embed)


# ===== MENSAGENS DOS CANAIS NOVOS =====
# Só escreve em canal que está totalmente vazio. Canal com qualquer mensagem não é tocado.
def chave_canal(nome):
    # "🎊・evento-da-manhã" -> "evento-da-manha" (sem emoji, separador e acento)
    n = unicodedata.normalize("NFKD", nome.lower())
    n = "".join(ch for ch in n if not unicodedata.combining(ch))
    return re.sub(r"^[^a-z0-9]+", "", n)


def achar_canais(guild, chave):
    return [c for c in guild.text_channels if chave_canal(c.name) == chave]


def ref_canal(guild, chave, padrao=None):
    achados = achar_canais(guild, chave)
    return achados[0].mention if achados else (padrao or f"#{chave}")


def texto_precos():
    linhas = []
    for v in VALORES:
        c = round(v * 100)
        linhas.append(f"• {formatar_reais_centavos(c)} + {formatar_reais_centavos(taxa_para_centavos(c))} taxa")
    return ("Cada jogador paga o **valor da partida + a taxa**. O vencedor recebe o **dobro do valor da partida**.\n\n"
            + "\n".join(linhas))


def mensagens_canais(g):
    ticket = next((c.mention for c in g.text_channels if "ticket-x1-br" in c.name), "o canal de ticket")
    ranking = next((c.mention for c in g.text_channels if "ranking-geral" in c.name), "#ranking-geral")
    carteira = next((c.mention for c in g.text_channels if "carteira" in c.name), "#carteira")
    regras_ev = ref_canal(g, "regras-evento")
    return {
        "evento": ("🎊 Eventos",
                   f"Os eventos da **Org X1 BR** serão divulgados aqui, com data, horário e como participar.\n"
                   f"As regras de cada evento ficam em {regras_ev}."),
        "regras-evento": ("📋 Regras dos eventos",
                          "Antes de cada evento, as regras e a premiação serão publicadas aqui. "
                          "Leia tudo antes de participar."),
        "ranking": ("🥇 Ranking",
                    f"O ranking oficial de vitórias fica em {ranking}.\nCada vitória vale **1 ponto**."),
        "premiacoes": ("🎖️ Premiações",
                       "**Partidas**\n"
                       "• O vencedor recebe o **dobro do valor da partida**, creditado na carteira.\n"
                       f"• Para sacar, use **Solicitar saque** no painel de {carteira}; a equipe faz as transferências manualmente.\n\n"
                       f"**Eventos**\nAs premiações dos eventos são divulgadas em {ref_canal(g, 'evento')}."),
        "evento-da-manha": ("🌅 Evento da manhã",
                            "Os eventos da manhã serão anunciados aqui, com horário e como participar."),
        "evento-pix": ("🎊 Evento Pix",
                       f"Os eventos com premiação em Pix serão anunciados aqui. Confira as regras em {regras_ev} antes de participar."),
        "dobro-coins": ("🪙 Dobro de coins",
                        "Quando houver promoção de **dobro de coins**, ela será anunciada aqui."),
        "evento-rank": ("👑 Evento rank",
                        "O evento do rank diário será divulgado aqui. Confira também o canal de regras."),
        "pontos": ("⭐ Pontos",
                   f"Cada vitória vale **1 ponto** no ranking.\n"
                   f"Veja a classificação em {ranking} e toque em **Meu ranking** para saber sua posição."),
        "ganhadores": ("🎖️ Ganhadores",
                       "Os ganhadores de eventos, sorteios e premiações da **Org X1 BR** serão divulgados aqui."),
        "perfil": ("👤 Perfil",
                   f"Para ver seu saldo, suas estatísticas e suas movimentações, use o painel de {carteira}.\n"
                   f"Para ver sua posição no ranking, toque em **Meu ranking** em {ranking}."),
        "avisos": ("🔔 Avisos",
                   "Os avisos oficiais da **Org X1 BR** serão publicados aqui pela equipe.\n"
                   "Ative as notificações deste canal para não perder nenhuma novidade."),
        "x1-br": ("🇧🇷 X1 BR",
                  "Bem-vindo ao chat da comunidade **Org X1 BR**!\n"
                  f"Converse com respeito e siga as regras do servidor. Qualquer problema, abra um ticket em {ticket}."),
        "seja-streamer": ("🎥 Seja streamer",
                          "Quer divulgar suas lives como streamer da **Org X1 BR**?\n"
                          f"Abra um ticket em {ticket} e fale com a equipe. Vagas e requisitos serão divulgados aqui."),
        "precos": ("💵 Valores das partidas", texto_precos()),
        "destaques-diarios": ("⭐ Destaques diários",
                              "Aqui a equipe publica os destaques do dia da **Org X1 BR**."),
        "vendas-ff": ("🔵 Vendas FF",
                      "Canal para anúncios de vendas ligadas ao Free Fire.\n\n"
                      "• Confira tudo com cuidado antes de pagar.\n"
                      f"• Em caso de golpe ou problema, abra um ticket em {ticket}.\n"
                      "• Respeite as regras do servidor."),
        "sorteio": ("🎰 Sorteios",
                    "Os sorteios da **Org X1 BR** serão anunciados aqui. Ative as notificações para participar!"),
        "vem-ser-analista": ("🕵️ Vem ser analista",
                             "Quer ajudar a equipe da **Org X1 BR** como analista?\n"
                             f"Abra um ticket em {ticket} e conte um pouco sobre você. Vagas e requisitos serão divulgados aqui."),
        "mural-wins": ("🥇 Mural de wins",
                       f"Mostre suas vitórias! Poste aqui o print das suas wins nas partidas.\n"
                       f"O ranking oficial fica em {ranking}."),
    }


async def preencher_canais(guild):
    # devolve (canais preenchidos, canais em que faltou permissão)
    feitos, falhas = [], []
    for chave, (titulo, texto) in mensagens_canais(guild).items():
        for canal in achar_canais(guild, chave):
            try:
                vazio = True
                async for _ in canal.history(limit=1):
                    vazio = False
                if not vazio:
                    continue
                e = discord.Embed(title=titulo, description=texto, color=0xE5C07B)
                e.set_footer(text="ORG X1 BR")
                await canal.send(embed=e)
                feitos.append(canal.mention)
            except (discord.Forbidden, discord.HTTPException):
                falhas.append(canal.name)
    return feitos, falhas


# ===== CARTEIRA EM REAIS (valores armazenados em centavos) =====
# O bot apenas registra os créditos de premiação; não recebe nem transfere dinheiro.
trava_carteira = asyncio.Lock()


def formatar_creditos(valor):
    # Compatibilidade de nome com chamadas antigas: agora recebe centavos.
    return formatar_reais_centavos(valor)


async def abrir_carteiras(guild):
    canal, msg, dados = await ler_dados(guild, "carteira-dados", "carteira",
                                        {"saldos_centavos": {}, "movimentos": [], "saques": {}})
    dados.setdefault("saldos_centavos", {})
    dados.setdefault("movimentos", [])
    dados.setdefault("saques", {})
    return canal, msg, dados


async def salvar_carteiras(canal, msg, dados):
    bruto = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    arquivo = discord.File(io.BytesIO(bruto), filename="carteira-reais.json")
    if msg:
        await msg.edit(attachments=[arquivo])
    else:
        await canal.send(file=arquivo)


def embed_carteira(membro, saldo, dados=None):
    dados = dados or {}
    movimentos = [
        m for m in dados.get("movimentos", [])
        if str(m.get("usuario")) == str(membro.id)
    ]
    recebidos = sum(int(m.get("valor_centavos", 0)) for m in movimentos if m.get("tipo") == "credito")
    removidos = sum(int(m.get("valor_centavos", 0)) for m in movimentos if m.get("tipo") == "debito")

    e = discord.Embed(
        title="💼 Carteira",
        description=(
            f"**{membro.display_name}**\n"
            f"💰 **Saldo disponível: {formatar_creditos(saldo)}**\n\n"
            "Confira abaixo o resumo da sua carteira."
        ),
        color=0xE5C07B)
    e.add_field(name="🟢 Créditos recebidos", value=formatar_creditos(recebidos), inline=True)
    e.add_field(name="🔴 Créditos removidos", value=formatar_creditos(removidos), inline=True)
    e.add_field(name="💼 Na carteira", value=formatar_creditos(saldo), inline=False)
    e.add_field(
        name="📌 Informações",
        value=(
            "• Seu saldo é pessoal e só você pode consultá-lo.\n"
            "• Os prêmios são registrados pelo bot após a confirmação do ADM.\n"
            "• A transferência e os pagamentos são feitos manualmente pela equipe."
        ),
        inline=False)
    if membro.guild.icon:
        e.set_image(url=membro.guild.icon.url)
    e.set_footer(text="ORG X1 BR • Estatísticas da carteira")
    return e


async def painel_carteira(guild):
    canal = discord.utils.get(guild.text_channels, name="💼・carteira")
    if canal is None:
        canal = await guild.create_text_channel("💼・carteira", overwrites={
            guild.default_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True,
                                                              send_messages=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                  embed_links=True, read_message_history=True)})

    e = discord.Embed(
        title="💼 CARTEIRA • ORG X1 BR",
        description=(
            "Consulte seu saldo em reais e acompanhe as movimentações da sua carteira.\n\n"
            "**Como consultar**\n"
            "1. Toque em **Carteira** para ver seu saldo e suas estatísticas.\n"
            "2. Em **Solicitar saque**, abra um chamado privado com a equipe.\n"
            "3. Toque no botão de **Histórico** para ver as últimas movimentações.\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🔒 **Privacidade:** somente você consegue visualizar seu saldo.\n"
            "💰 **Aviso:** o bot apenas registra os prêmios; a equipe realiza manualmente as transferências."
        ),
        color=0xE5C07B)
    if guild.icon:
        e.set_image(url=guild.icon.url)
    e.set_footer(text="ORG X1 BR • Sistema de carteira")

    async for msg in canal.history(limit=20):
        if (msg.author == guild.me and msg.embeds
                and msg.embeds[0].title in ("💼 CARTEIRA • ORG X1 BR", "💼 Carteira Org X1 BR")):
            return await msg.edit(embed=e, view=CarteiraView())
    return await canal.send(embed=e, view=CarteiraView())


async def canal_saques_publicos(guild):
    """Canal público e somente leitura para o histórico de saques concluídos."""
    nome = "💸・saques"
    canal = discord.utils.get(guild.text_channels, name=nome)
    publico = discord.PermissionOverwrite(
        view_channel=True, read_message_history=True, send_messages=False,
        add_reactions=False, create_public_threads=False, create_private_threads=False)
    bot_perms = discord.PermissionOverwrite(
        view_channel=True, read_message_history=True, send_messages=True,
        embed_links=True, attach_files=True, manage_messages=True)

    if canal is None:
        canal = await guild.create_text_channel(
            nome,
            topic="Registro público dos saques concluídos da ORG X1 BR.",
            overwrites={guild.default_role: publico, guild.me: bot_perms})
    else:
        await canal.set_permissions(guild.default_role, overwrite=publico)
        if guild.me:
            await canal.set_permissions(guild.me, overwrite=bot_perms)
    return canal


async def registrar_saque_publico(guild, membro, valor_centavos):
    canal = await canal_saques_publicos(guild)
    agora = int(time.time())
    e = discord.Embed(
        title="💸 SAQUE REALIZADO • ORG X1 BR",
        description=(
            f"**{membro.display_name if membro else 'Membro'}** recebeu um saque.\n\n"
            f"**Valor enviado**\n## {formatar_creditos(valor_centavos)}\n\n"
            f"**Recebedor:** {membro.mention if membro else 'Usuário não localizado'}\n"
            f"**Data:** <t:{agora}:F>\n"
            "**Status:** ✅ Pix enviado"
        ),
        color=0xE5C07B)
    if membro:
        e.set_thumbnail(url=membro.display_avatar.url)
    if guild.banner:
        e.set_image(url=guild.banner.url)
    elif guild.icon:
        e.set_image(url=guild.icon.url)
    e.set_footer(text="ORG X1 BR • Registro público de saques")
    await canal.send(embed=e)


class ModalSaque(discord.ui.Modal, title="Solicitar saque"):
    chave_pix = discord.ui.TextInput(
        label="Sua chave Pix", placeholder="CPF, CNPJ, e-mail, telefone ou chave aleatória",
        min_length=1, max_length=100)

    async def on_submit(self, it: discord.Interaction):
        g = it.guild
        nome = f"saque-{it.user.id}"
        aberto = discord.utils.get(g.text_channels, name=nome)
        if aberto:
            return await it.response.send_message(
                f"Você já tem um pedido aberto: {aberto.mention}", ephemeral=True)

        async with trava_carteira:
            _, _, dados = await abrir_carteiras(g)
            saldo = int(dados.setdefault("saldos_centavos", {}).get(str(it.user.id), 0))
        if saldo <= 0:
            return await it.response.send_message(
                "Você não tem saldo disponível para solicitar um saque.", ephemeral=True)

        ver = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, attach_files=True,
            read_message_history=True)
        perms = {
            g.default_role: discord.PermissionOverwrite(view_channel=False),
            g.me: ver,
            it.user: ver,
        }
        cargo = discord.utils.get(g.roles, name=CARGO_LIDER)
        if cargo:
            perms[cargo] = ver
        canal = await g.create_text_channel(nome, overwrites=perms)

        e = discord.Embed(title="💸 Solicitação de saque", color=0xE5C07B)
        e.description = (
            f"**Solicitante:** {it.user.mention}\n"
            f"**Valor solicitado:** {formatar_creditos(saldo)}\n"
            f"**Chave Pix:** `{self.chave_pix.value.strip()}`\n\n"
            "A equipe fará a transferência manualmente. O bot não realiza Pix. "
            "Após o pagamento, um responsável deverá confirmar a conclusão pelo botão abaixo."
        )
        e.set_footer(text=f"saque|{it.user.id}|{saldo}|pendente")
        mencoes = [it.user.mention, f"<@{g.owner_id}>"]
        if cargo:
            mencoes.append(cargo.mention)
        await canal.send(
            content=" • ".join(mencoes), embed=e, view=PedidoSaqueView())
        await it.response.send_message(
            f"Seu pedido de saque foi aberto: {canal.mention}", ephemeral=True)


class PedidoSaqueView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Concluir transação", emoji="✅", style=discord.ButtonStyle.success,
        custom_id="saque:concluir")
    async def concluir(self, it: discord.Interaction, _):
        if not da_equipe(it.user):
            return await it.response.send_message(
                "Somente o dono e o Sub dono podem concluir o saque.", ephemeral=True)
        if not it.message.embeds:
            return await it.response.send_message("Não encontrei os dados deste saque.", ephemeral=True)

        e = it.message.embeds[0]
        try:
            prefixo, solicitante_id, valor_txt, status_pedido = e.footer.text.split("|")
            if prefixo != "saque":
                raise ValueError
            solicitante_id = int(solicitante_id)
            valor_centavos = int(valor_txt)
        except (ValueError, AttributeError):
            return await it.response.send_message("Os dados deste pedido estão inválidos.", ephemeral=True)

        if status_pedido != "pendente":
            return await it.response.send_message("Este saque já foi concluído.", ephemeral=True)

        await it.response.defer()
        async with trava_carteira:
            canal_dados, msg_dados, dados = await abrir_carteiras(it.guild)
            saques = dados.setdefault("saques", {})
            chave_saque = str(it.channel.id)
            estado = saques.get(chave_saque, "pendente")
            if estado != "pendente":
                return await it.followup.send("Este saque já foi concluído.", ephemeral=True)

            saldos = dados.setdefault("saldos_centavos", {})
            saldo_atual = int(saldos.get(str(solicitante_id), 0))
            if saldo_atual < valor_centavos:
                return await it.followup.send(
                    "O saldo atual está menor que o valor solicitado. Confira a carteira antes de concluir.",
                    ephemeral=True)

            saldos[str(solicitante_id)] = saldo_atual - valor_centavos
            dados.setdefault("movimentos", []).append({
                "tipo": "debito", "usuario": str(solicitante_id),
                "valor_centavos": valor_centavos,
                "descricao": f"Saque concluído manualmente no chamado {it.channel.id}",
                "saque": it.channel.id, "quando": int(time.time())})
            dados["movimentos"] = dados["movimentos"][-500:]
            saques[chave_saque] = "concluido"
            await salvar_carteiras(canal_dados, msg_dados, dados)

        e.color = 0x2ECC71
        e.add_field(name="Status", value=f"✅ Concluído por {it.user.mention}", inline=False)
        e.set_footer(text=f"saque|{solicitante_id}|{valor_centavos}|concluido")
        await it.message.edit(embed=e, view=SaqueConcluidoView())

        # Publica somente o saque concluído; a chave Pix nunca é enviada ao canal público.
        membro = it.guild.get_member(solicitante_id)
        try:
            await registrar_saque_publico(it.guild, membro, valor_centavos)
        except discord.HTTPException:
            await it.channel.send(
                "⚠️ O saldo foi atualizado, mas não consegui publicar o registro no canal público de saques. "
                "Avise a equipe para conferir as permissões do canal 💸・saques."
            )

        canal_suporte = next(
            (c for c in it.guild.text_channels if c.name == "🇧🇷・ticket-x1-br"), None)
        suporte = canal_suporte.mention if canal_suporte else "#🇧🇷・ticket-x1-br"
        membro = it.guild.get_member(solicitante_id)
        confirmacao = discord.Embed(
            title="✅ Saque concluído",
            description=(
                f"A equipe informou que realizou a transferência de **{formatar_creditos(valor_centavos)}**.\n\n"
                "**Confirme se o dinheiro caiu na sua conta.** Se não tiver recebido, abra um chamado em "
                f"{suporte} para verificarmos.\n\n"
                "Quando terminar, toque em **Entendi, fechar** para encerrar este canal."
            ),
            color=0x2ECC71)
        confirmacao.set_footer(text=f"saque|{solicitante_id}|{valor_centavos}|concluido")
        await it.channel.send(
            content=(f"{membro.mention if membro else f'<@{solicitante_id}>'} **Seu saque foi concluído!**"),
            embed=confirmacao, view=SaqueConcluidoView())


class SaqueConcluidoView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Entendi, fechar", emoji="🔒", style=discord.ButtonStyle.secondary,
        custom_id="saque:fechar")
    async def fechar(self, it: discord.Interaction, _):
        try:
            prefixo, solicitante_id, _, status_pedido = it.message.embeds[0].footer.text.split("|")
            solicitante_id = int(solicitante_id)
        except (ValueError, AttributeError, IndexError):
            return await it.response.send_message("Não foi possível validar este chamado.", ephemeral=True)
        if prefixo != "saque" or status_pedido != "concluido":
            return await it.response.send_message("Este saque ainda não foi concluído.", ephemeral=True)
        if it.user.id != solicitante_id:
            return await it.response.send_message(
                "Somente a pessoa que solicitou o saque pode fechar este chamado.", ephemeral=True)
        await it.response.send_message("Chamado encerrado. Obrigado!", ephemeral=True)
        await it.channel.delete(reason=f"Saque encerrado pelo solicitante {it.user.id}")


class CarteiraView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Carteira", emoji="👛", style=discord.ButtonStyle.primary, custom_id="carteira:saldo")
    async def saldo(self, it: discord.Interaction, _):
        await it.response.defer(ephemeral=True)
        async with trava_carteira:
            _, _, dados = await abrir_carteiras(it.guild)
            saldo = int(dados["saldos_centavos"].get(str(it.user.id), 0))
        await it.followup.send(embed=embed_carteira(it.user, saldo, dados), ephemeral=True)

    @discord.ui.button(label="Solicitar saque", emoji="↗️", style=discord.ButtonStyle.secondary, custom_id="carteira:sacar")
    async def sacar(self, it: discord.Interaction, _):
        async with trava_carteira:
            _, _, dados = await abrir_carteiras(it.guild)
            saldo = int(dados.setdefault("saldos_centavos", {}).get(str(it.user.id), 0))
        if saldo <= 0:
            return await it.response.send_message(
                "Você precisa ter saldo disponível na carteira para solicitar um saque.", ephemeral=True)
        nome = f"saque-{it.user.id}"
        aberto = discord.utils.get(it.guild.text_channels, name=nome)
        if aberto:
            return await it.response.send_message(
                f"Você já tem um pedido aberto: {aberto.mention}", ephemeral=True)
        await it.response.send_modal(ModalSaque())

    @discord.ui.button(label="Histórico", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="carteira:historico")
    async def historico(self, it: discord.Interaction, _):
        await it.response.defer(ephemeral=True)
        async with trava_carteira:
            _, _, dados = await abrir_carteiras(it.guild)

        movimentos = [
            m for m in dados.get("movimentos", [])
            if str(m.get("usuario")) == str(it.user.id)
        ][-10:]
        e = discord.Embed(title="📋 Histórico da carteira", color=0xE5C07B)
        if movimentos:
            linhas = []
            for mov in reversed(movimentos):
                sinal = "+" if mov.get("tipo") == "credito" else "-"
                tipo = "Crédito" if mov.get("tipo") == "credito" else "Débito"
                quando = int(mov.get("quando", 0))
                data = f"<t:{quando}:d>" if quando else "Data não registrada"
                linhas.append(
                    f"**{tipo} {sinal}{formatar_creditos(mov.get('valor_centavos', 0))}**"
                    f"\n{data} • {mov.get('descricao', 'Movimentação')}"
                )
            e.description = "\n\n".join(linhas)
        else:
            e.description = "Você ainda não possui movimentações na carteira."
        if it.guild.icon:
            e.set_thumbnail(url=it.guild.icon.url)
        e.set_footer(text="ORG X1 BR • Últimas 10 movimentações")
        await it.followup.send(embed=e, ephemeral=True)




# ===== FINANCEIRO DOS ADMs: APs concluídos, pagamentos e histórico =====
from zoneinfo import ZoneInfo

FUSO_ORG = ZoneInfo("America/Sao_Paulo")
CANAL_DADOS_ADM = "financeiro-adm-dados"
trava_financeiro = asyncio.Lock()


def padrao_financeiro_adm():
    return {
        "config": {"horario": "20:00", "notificar": "ambos"},
        "adms": {},
        "partidas": [],
        "pagamentos": [],
        "notificacoes": {}
    }


async def abrir_financeiro_adm(guild):
    canal, msg, dados = await ler_dados(
        guild, CANAL_DADOS_ADM, "financeiro-adm", padrao_financeiro_adm())
    dados.setdefault("config", {"horario": "20:00", "notificar": "ambos"})
    dados["config"].setdefault("horario", "20:00")
    dados["config"].setdefault("notificar", "ambos")
    dados.setdefault("adms", {})
    dados.setdefault("partidas", [])
    dados.setdefault("pagamentos", [])
    dados.setdefault("notificacoes", {})
    return canal, msg, dados


async def salvar_financeiro_adm(canal, msg, dados):
    bruto = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    arquivo = discord.File(io.BytesIO(bruto), filename="financeiro-adms.json")
    if msg:
        await msg.edit(attachments=[arquivo])
    else:
        await canal.send(file=arquivo)


def formatar_centavos_assinado(valor):
    valor = int(valor)
    sinal = "-" if valor < 0 else ""
    return sinal + formatar_reais_centavos(abs(valor))


def partidas_pendentes_adm(dados, adm_id):
    pagas = {
        str(pid)
        for pagamento in dados.get("pagamentos", [])
        if str(pagamento.get("adm_id")) == str(adm_id)
        for pid in pagamento.get("partidas", [])
    }
    return [
        p for p in dados.get("partidas", [])
        if str(p.get("adm_id")) == str(adm_id)
        and p.get("status", "pendente") == "pendente"
        and str(p.get("id")) not in pagas
    ]


def resumo_adm(dados, adm_id):
    pendentes = partidas_pendentes_adm(dados, adm_id)
    agrupado = {}
    total = 0
    quantidade_aps = 0
    ajustes = 0
    for partida in pendentes:
        valor_base = int(partida.get("valor_base_centavos", 0))
        valor = int(partida.get("valor_centavos", 0))
        item = agrupado.setdefault(valor_base, {"quantidade": 0, "total": 0, "ajustes": 0})
        eh_ajuste = str(partida.get("id", "")).startswith(("estorno-", "recredito-"))
        if eh_ajuste:
            item["ajustes"] += 1
            ajustes += 1
        else:
            item["quantidade"] += 1
            quantidade_aps += 1
        item["total"] += valor
        total += valor
    return pendentes, agrupado, total, quantidade_aps, ajustes



def canal_financeiro_adm(guild, adm_id):
    return discord.utils.get(guild.text_channels, name=f"adm-financeiro-{adm_id}")


async def atualizar_painel_individual_adm(guild, adm_id):
    canal = canal_financeiro_adm(guild, adm_id)
    if canal is None:
        return
    _, _, dados = await abrir_financeiro_adm(guild)
    pendentes, agrupado, total, quantidade_aps, ajustes = resumo_adm(dados, adm_id)
    membro = guild.get_member(int(adm_id))
    nome = membro.mention if membro else f"<@{adm_id}>"
    e = discord.Embed(
        title="💼 Financeiro individual do ADM",
        description=f"**ADM:** {nome}\n**Partidas AP pendentes:** {quantidade_aps}\n"
                    f"**Total líquido a receber:** {formatar_centavos_assinado(total)}",
        color=0xE5C07B if total else 0x7F8C8D)
    if agrupado:
        linhas = []
        for valor_base, item in sorted(agrupado.items(), reverse=True):
            linhas.append(
                f"• AP {formatar_reais_centavos(valor_base)} + taxa "
                f"{formatar_reais_centavos(taxa_para_centavos(valor_base))} — "
                f"{item['quantidade']} partida(s) — "
                f"{formatar_centavos_assinado(item['total'])} líquido dos 2 lados")
        e.add_field(name="Detalhamento por valor da partida", value="\n".join(linhas)[:1024], inline=False)
    if ajustes:
        e.add_field(name="Ajustes de partidas desfeitas", value=str(ajustes), inline=True)
    if not pendentes:
        e.add_field(name="Pendências", value="Nenhuma partida pendente no momento.", inline=False)

    pagamentos = [
        p for p in dados.get("pagamentos", [])
        if str(p.get("adm_id")) == str(adm_id)
    ][-5:]
    if pagamentos:
        linhas = []
        for pg in reversed(pagamentos):
            quando = int(pg.get("quando", 0))
            linhas.append(
                f"• {formatar_reais_centavos(int(pg.get('total_centavos', 0)))} — "
                f"<t:{quando}:f> — confirmado por <@{pg.get('confirmado_por')}>")
        e.add_field(name="Últimos pagamentos confirmados", value="\n".join(linhas)[:1024], inline=False)
    e.set_footer(text=f"adm-financeiro|{adm_id}")
    msg_painel = None
    async for msg in canal.history(limit=20):
        if msg.author == guild.me and msg.embeds and msg.embeds[0].footer.text.startswith("adm-financeiro|"):
            msg_painel = msg
            break
    view = ConfirmarPagamentoAdmView()
    view.confirmar.disabled = total <= 0
    if msg_painel:
        await msg_painel.edit(embed=e, view=view)
    else:
        await canal.send(embed=e, view=view)


async def criar_canal_financeiro_adm(guild, membro):
    nome = f"adm-financeiro-{membro.id}"
    canal = discord.utils.get(guild.text_channels, name=nome)
    if canal is None:
        acesso = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True,
            attach_files=True, embed_links=True)
        perms = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: acesso,
            membro: acesso,
        }
        dono = guild.get_member(guild.owner_id)
        if dono:
            perms[dono] = acesso
        cargo_lider = discord.utils.get(guild.roles, name=CARGO_LIDER)
        if cargo_lider:
            perms[cargo_lider] = acesso
        canal = await guild.create_text_channel(
            nome, overwrites=perms,
            topic=f"Financeiro privado do ADM {membro.id}; histórico permanente de APs e pagamentos.")
        await canal.send(
            f"{membro.mention} este é seu canal financeiro privado. "
            "Aqui ficam registrados os APs concluídos que você puxar, separados por valor, "
            "e os pagamentos feitos pela organização.")
    async with trava_financeiro:
        canal_dados, msg_dados, dados = await abrir_financeiro_adm(guild)
        dados["adms"].setdefault(str(membro.id), {})["canal_id"] = canal.id
        await salvar_financeiro_adm(canal_dados, msg_dados, dados)
    await atualizar_painel_individual_adm(guild, str(membro.id))
    return canal


async def registrar_ap_adm(guild, adm_id, room_id, valor_base_centavos):
    """Registra uma única vez, apenas quando um vencedor é confirmado."""
    if not adm_id or int(valor_base_centavos) <= 0:
        return
    adm_id = str(adm_id)
    room_id = str(room_id)
    async with trava_financeiro:
        canal, msg, dados = await abrir_financeiro_adm(guild)
        existente = next((p for p in dados["partidas"] if str(p.get("id")) == room_id), None)
        if existente:
            if existente.get("status") == "revertida":
                existente["status"] = "pendente"
                existente["reconfirmada_quando"] = int(time.time())
                estorno = next(
                    (p for p in dados["partidas"]
                     if str(p.get("id")) == f"estorno-{room_id}"),
                    None)
                if estorno:
                    estorno_pago = any(
                        str(estorno.get("id")) in {str(x) for x in pg.get("partidas", [])}
                        for pg in dados["pagamentos"]
                        if str(pg.get("adm_id")) == adm_id)
                    if estorno_pago:
                        # O estorno já foi abatido de um pagamento anterior: credita de volta no próximo.
                        dados["partidas"].append({
                            "id": f"recredito-{room_id}-{int(time.time())}",
                            "adm_id": adm_id,
                            "valor_base_centavos": int(existente.get("valor_base_centavos", 0)),
                            "valor_centavos": int(existente.get("valor_centavos", 0)),
                            "quando": int(time.time()),
                            "status": "pendente",
                            "descricao": f"Recrédito da partida {room_id}"
                        })
                    elif estorno.get("status") == "pendente":
                        estorno["status"] = "revertida"
                        estorno["cancelado_quando"] = int(time.time())
                await salvar_financeiro_adm(canal, msg, dados)
            else:
                return
        else:
            # Soma o que cada jogador efetivamente paga (AP + taxa) dos dois lados.
            taxa_centavos = taxa_para_centavos(int(valor_base_centavos))
            por_jogador = int(valor_base_centavos) + taxa_centavos
            total = por_jogador * 2
            dados["partidas"].append({
                "id": room_id,
                "adm_id": adm_id,
                "valor_base_centavos": int(valor_base_centavos),
                "taxa_centavos": taxa_centavos,
                "valor_por_jogador_centavos": por_jogador,
                "valor_centavos": total,
                "quando": int(time.time()),
                "status": "pendente"
            })
            dados["adms"].setdefault(adm_id, {"canal_id": None})
            await salvar_financeiro_adm(canal, msg, dados)
    membro = guild.get_member(int(adm_id))
    if membro:
        await criar_canal_financeiro_adm(guild, membro)
    await atualizar_painel_individual_adm(guild, adm_id)



async def reverter_ap_adm(guild, room_id):
    """Desfaz AP se um resultado for desfeito; nunca apaga o registro original."""
    room_id = str(room_id)
    async with trava_financeiro:
        canal, msg, dados = await abrir_financeiro_adm(guild)
        original = next((p for p in dados["partidas"] if str(p.get("id")) == room_id), None)
        if not original or original.get("status") == "revertida":
            return
        ja_pago = any(
            str(original["id"]) in {str(x) for x in pg.get("partidas", [])}
            for pg in dados["pagamentos"] if str(pg.get("adm_id")) == str(original.get("adm_id"))
        )
        original["status"] = "revertida"
        original["revertida_quando"] = int(time.time())
        if ja_pago:
            # Estorno já pago vira ajuste negativo no próximo fechamento.
            dados["partidas"].append({
                "id": f"estorno-{room_id}",
                "adm_id": str(original["adm_id"]),
                "valor_base_centavos": int(original.get("valor_base_centavos", 0)),
                "valor_centavos": -int(original.get("valor_centavos", 0)),
                "quando": int(time.time()),
                "status": "pendente",
                "descricao": f"Estorno da partida {room_id}"
            })
        await salvar_financeiro_adm(canal, msg, dados)
    await atualizar_painel_individual_adm(guild, str(original["adm_id"]))


class ConfirmarPagamentoAdmView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Confirmar pagamento", emoji="✅",
        style=discord.ButtonStyle.success, custom_id="adm_financeiro:confirmar")
    async def confirmar(self, it: discord.Interaction, _):
        if not da_equipe(it.user):
            return await it.response.send_message(
                "Somente o dono e o Sub dono podem confirmar pagamentos de ADM.", ephemeral=True)
        if not it.message.embeds or not it.message.embeds[0].footer.text.startswith("adm-financeiro|"):
            return await it.response.send_message("Painel financeiro inválido.", ephemeral=True)
        adm_id = it.message.embeds[0].footer.text.split("|", 1)[1]
        await it.response.defer(ephemeral=True)
        async with trava_financeiro:
            canal_dados, msg_dados, dados = await abrir_financeiro_adm(it.guild)
            pendentes = partidas_pendentes_adm(dados, adm_id)
            total = sum(int(p.get("valor_centavos", 0)) for p in pendentes)
            if not pendentes or total <= 0:
                await atualizar_painel_individual_adm(it.guild, adm_id)
                return await it.followup.send(
                    "Não existe valor positivo pendente para pagar a este ADM.", ephemeral=True)
            ids_partidas = [str(p["id"]) for p in pendentes]
            pagamento_id = f"{adm_id}-{int(time.time())}-{it.user.id}"
            dados["pagamentos"].append({
                "id": pagamento_id,
                "adm_id": adm_id,
                "partidas": ids_partidas,
                "total_centavos": total,
                "quando": int(time.time()),
                "confirmado_por": str(it.user.id)
            })
            await salvar_financeiro_adm(canal_dados, msg_dados, dados)
        await atualizar_painel_individual_adm(it.guild, adm_id)
        await it.followup.send(
            f"✅ Pagamento de **{formatar_reais_centavos(total)}** registrado para <@{adm_id}>. "
            f"Confirmado por {it.user.mention}; histórico preservado.",
            ephemeral=True)


class ModalHorarioPagamentoAdm(discord.ui.Modal, title="Horário de pagamento dos ADMs"):
    horario = discord.ui.TextInput(
        label="Horário (Brasília, HH:MM)", placeholder="20:00",
        min_length=5, max_length=5)

    async def on_submit(self, it: discord.Interaction):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
        await it.response.defer(ephemeral=True)
        valor = self.horario.value.strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", valor):
            return await it.followup.send("Horário inválido. Use HH:MM, por exemplo 20:30.", ephemeral=True)
        async with trava_financeiro:
            canal, msg, dados = await abrir_financeiro_adm(it.guild)
            dados["config"]["horario"] = valor
            await salvar_financeiro_adm(canal, msg, dados)
        await painel_config_financeiro_adm(it.guild)
        await it.followup.send(
            f"✅ Horário de aviso/pagamento dos ADMs definido para **{valor} (Brasília)**.",
            ephemeral=True)


class AlvoAvisoAdmSelect(discord.ui.Select):
    def __init__(self, alvo="ambos"):
        super().__init__(
            placeholder="Quem será mencionado no lembrete?",
            min_values=1, max_values=1,
            options=[
                discord.SelectOption(label="Dono", value="dono", default=alvo == "dono"),
                discord.SelectOption(label="Sub dono", value="subdono", default=alvo == "subdono"),
                discord.SelectOption(label="Dono e Sub dono", value="ambos", default=alvo == "ambos"),
            ],
            custom_id="adm_financeiro:alvo")

    async def callback(self, it: discord.Interaction):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
        await it.response.defer(ephemeral=True)
        async with trava_financeiro:
            canal, msg, dados = await abrir_financeiro_adm(it.guild)
            dados["config"]["notificar"] = self.values[0]
            await salvar_financeiro_adm(canal, msg, dados)
        await painel_config_financeiro_adm(it.guild)
        await it.followup.send(
            f"✅ Lembretes configurados para: **{self.values[0]}**.", ephemeral=True)


class ConfigFinanceiroAdmView(discord.ui.View):
    def __init__(self, alvo="ambos"):
        super().__init__(timeout=None)
        self.add_item(AlvoAvisoAdmSelect(alvo))

    @discord.ui.button(
        label="Configurar horário", emoji="🕒",
        style=discord.ButtonStyle.primary, custom_id="adm_financeiro:horario")
    async def horario(self, it: discord.Interaction, _):
        if not da_equipe(it.user):
            return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
        await it.response.send_modal(ModalHorarioPagamentoAdm())


async def painel_config_financeiro_adm(guild):
    canal = await canal_config_pix(guild)
    async with trava_financeiro:
        _, _, dados = await abrir_financeiro_adm(guild)
    e = discord.Embed(
        title="💸 Pagamentos dos ADMs",
        description=(
            f"**Horário configurado:** {dados['config'].get('horario', '20:00')} (Brasília)\n"
            f"**Lembrete para:** {dados['config'].get('notificar', 'ambos')}\n\n"
            "O bot soma os APs concluídos de cada ADM e avisa somente quando houver valor pendente. "
            "Partidas canceladas não entram no cálculo. O botão de confirmação fica no canal privado do ADM."
        ),
        color=0xE5C07B)
    view = ConfigFinanceiroAdmView(dados["config"].get("notificar", "ambos"))
    async for msg in canal.history(limit=30):
        if msg.author == guild.me and msg.embeds and msg.embeds[0].title == "💸 Pagamentos dos ADMs":
            return await msg.edit(embed=e, view=view)
    await canal.send(embed=e, view=view)


async def lembretes_pagamento_adm(guild):
    agora = datetime.now(FUSO_ORG)
    data_chave = agora.strftime("%Y-%m-%d")
    async with trava_financeiro:
        canal_dados, msg_dados, dados = await abrir_financeiro_adm(guild)
        horario = str(dados["config"].get("horario", "20:00"))
        if agora.strftime("%H:%M") < horario:
            return
        alvo = dados["config"].get("notificar", "ambos")
        pendencias = {}
        for adm_id in {str(p.get("adm_id")) for p in dados["partidas"]
                       if p.get("status", "pendente") == "pendente"}:
            itens = partidas_pendentes_adm(dados, adm_id)
            total = sum(int(p.get("valor_centavos", 0)) for p in itens)
            quantidade_aps = sum(
                1 for p in itens
                if not str(p.get("id", "")).startswith(("estorno-", "recredito-")))
            quantidade_ajustes = len(itens) - quantidade_aps
            if itens and total > 0 and dados["notificacoes"].get(adm_id) != data_chave:
                pendencias[adm_id] = (quantidade_aps, quantidade_ajustes, total)
    if not pendencias:
        return  # Sem APs concluídos/saldo pendente: não notifica ninguém.

    ids = []
    if alvo in ("dono", "ambos"):
        ids.append(guild.owner_id)
    if alvo in ("subdono", "ambos"):
        cargo = discord.utils.get(guild.roles, name=CARGO_LIDER)
        if cargo:
            ids.extend(m.id for m in cargo.members)
    mencoes = " ".join(f"<@{uid}>" for uid in dict.fromkeys(ids))

    enviados = []
    for adm_id, (quantidade, ajustes, total) in pendencias.items():
        canal_adm = canal_financeiro_adm(guild, adm_id)
        if canal_adm is None:
            membro = guild.get_member(int(adm_id))
            if membro:
                canal_adm = await criar_canal_financeiro_adm(guild, membro)
        if canal_adm:
            await canal_adm.send(
                f"🔔 {mencoes} — existe pagamento pendente para <@{adm_id}>: "
                f"**{quantidade} AP(s)** e **{ajustes} ajuste(s)**, "
                f"total **{formatar_centavos_assinado(total)}**. "
                "Confira e, após realizar a transferência, confirme no painel abaixo.")
            enviados.append(adm_id)

    if enviados:
        async with trava_financeiro:
            canal_dados, msg_dados, dados = await abrir_financeiro_adm(guild)
            for adm_id in enviados:
                dados["notificacoes"][adm_id] = data_chave
            await salvar_financeiro_adm(canal_dados, msg_dados, dados)



@tasks.loop(minutes=1)
async def verificar_pagamentos_adms():
    for guild in bot.guilds:
        try:
            await lembretes_pagamento_adm(guild)
        except Exception as e:
            print(f"Falha nos lembretes financeiros dos ADMs: {e!r}")





async def desativar_aprovacoes_de_idade_antigas(guild):
    """Preserva o histórico antigo, mas desativa botões de aprovação/expulsão por idade."""
    canal = discord.utils.get(guild.text_channels, name="aprovacoes")
    if canal is None:
        return
    async for msg in canal.history(limit=100):
        if msg.author == guild.me and msg.components:
            try:
                await msg.edit(view=None)
            except discord.HTTPException:
                pass
    if canal.name == "aprovacoes":
        try:
            await canal.edit(name="arquivo-aprovacoes-antigas")
        except discord.HTTPException:
            pass
    try:
        await canal.send(
            "ℹ️ A verificação de idade para jogadores foi desativada. "
            "Todos podem entrar na fila e jogar sem aprovação manual.")
    except discord.HTTPException:
        pass


class Bot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def on_member_join(self, membro):
        # Jogadores entram e podem jogar sem aprovação manual de idade.
        return

    async def on_ready(self):
        for guild in self.guilds:
            await desativar_aprovacoes_de_idade_antigas(guild)
            await painel_controle(guild)
            await painel_vaga(guild)
            await postar(guild, "ticket-x1-br", discord.Embed(
                title="🎟️ Suporte", color=0xE5C07B,
                description="Denúncia de xit, erro no resultado ou dúvida? Abra um ticket."), Ticket())
            await postar(guild, "como-apostar", discord.Embed(title="🕹️ Como jogar", color=0xE5C07B, description=COMO))
            await preencher_canais(guild)
            await sem_travar(painel_ranking(guild))
            await sem_travar(painel_carteira(guild))
            await canal_saques_publicos(guild)
            await canal_config_pix(guild)
            await painel_config_financeiro_adm(guild)
            cargo_adm = discord.utils.get(guild.roles, name=CARGO_ADM)
            if cargo_adm:
                for membro_adm in cargo_adm.members:
                    if membro_adm.bot or canal_financeiro_adm(guild, membro_adm.id):
                        continue
                    try:
                        await criar_canal_financeiro_adm(guild, membro_adm)
                    except discord.HTTPException as erro:
                        print(f"Não consegui criar o financeiro de {membro_adm.id}: {erro!r}")
            await painel_disponiveis(guild)
            await canal_equipe(guild, "espera")
            await ajustar_acesso(guild, (await ler_estado(guild))[1])
        if not getattr(self, "filas_restauradas", False):
            self.filas_restauradas = True
            for guild in self.guilds:
                try:
                    await reconstruir_filas(guild)
                except discord.HTTPException as e:
                    print(f"Não consegui restaurar as filas: {e!r}")
        if not sinal.is_running():
            sinal.start()
        if not backup_diario.is_running():
            backup_diario.start()
        if not limpar_salas_sem_pagamento.is_running():
            limpar_salas_sem_pagamento.start()
        if not verificar_pagamentos_adms.is_running():
            verificar_pagamentos_adms.start()
        if not relatorios_diarios.is_running():
            relatorios_diarios.start()
        print("Conectado como", self.user)

    async def close(self):
        sinal.cancel()
        backup_diario.cancel()
        limpar_salas_sem_pagamento.cancel()
        verificar_pagamentos_adms.cancel()
        relatorios_diarios.cancel()
        if not getattr(self, "perdeu_lideranca", False):   # se perdeu a vaga, o novo líder cuida do status
            for g in self.guilds:
                try:
                    await status(g, False)
                except discord.HTTPException:
                    pass
        await super().close()

    async def setup_hook(self):
        self.add_view(Painel())
        self.add_view(FecharSala())
        self.add_view(Controle())
        self.add_view(Disponibilidade())
        self.add_view(Atender())
        self.add_view(Vaga())
        self.add_view(Analise())
        self.add_view(Ciente())
        self.add_view(Ranking())
        self.add_view(Desfazer())
        self.add_view(Ticket())
        self.add_view(FecharTicket())
        self.add_view(IniciarSala())
        self.add_view(ConfirmarPartidaView())
        self.add_view(CarteiraView())
        self.add_view(PedidoSaqueView())
        self.add_view(SaqueConcluidoView())
        self.add_view(ConfigPixView())
        self.add_view(ConfirmarPagamentoView())
        self.add_view(ConfirmarPagamentoAdmView())
        self.add_view(ConfigFinanceiroAdmView())
        await self.tree.sync()


bot = Bot()


@bot.tree.command(name="carteira_adicionar", description="Adiciona um valor em reais à carteira de um membro")
@app_commands.guild_only()
async def carteira_adicionar(it: discord.Interaction, jogador: discord.Member,
                             valor: app_commands.Range[float, 0.01, 1000000.0]):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono podem fazer isso.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    centavos = int(round(valor * 100))
    async with trava_carteira:
        canal, msg, dados = await abrir_carteiras(it.guild)
        chave = str(jogador.id)
        dados["saldos_centavos"][chave] = int(dados["saldos_centavos"].get(chave, 0)) + centavos
        dados["movimentos"].append({"tipo": "credito", "usuario": chave, "valor_centavos": centavos,
                                    "descricao": f"Adicionado manualmente por {it.user.id}", "quando": int(time.time())})
        dados["movimentos"] = dados["movimentos"][-500:]
        await salvar_carteiras(canal, msg, dados)
        saldo = dados["saldos_centavos"][chave]
    await it.followup.send(f"Adicionados **{formatar_creditos(centavos)}** para {jogador.mention}. Saldo: **{formatar_creditos(saldo)}**.", ephemeral=True)


@bot.tree.command(name="carteira_remover", description="Remove um valor em reais da carteira de um membro")
@app_commands.guild_only()
async def carteira_remover(it: discord.Interaction, jogador: discord.Member,
                           valor: app_commands.Range[float, 0.01, 1000000.0]):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono podem fazer isso.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    centavos = int(round(valor * 100))
    async with trava_carteira:
        canal, msg, dados = await abrir_carteiras(it.guild)
        chave = str(jogador.id)
        saldo = int(dados["saldos_centavos"].get(chave, 0))
        removido = min(saldo, centavos)
        dados["saldos_centavos"][chave] = saldo - removido
        dados["movimentos"].append({"tipo": "debito", "usuario": chave, "valor_centavos": removido,
                                    "descricao": f"Removido manualmente por {it.user.id}", "quando": int(time.time())})
        dados["movimentos"] = dados["movimentos"][-500:]
        await salvar_carteiras(canal, msg, dados)
        novo_saldo = dados["saldos_centavos"][chave]
    await it.followup.send(f"Removidos **{formatar_creditos(removido)}** de {jogador.mention}. Saldo: **{formatar_creditos(novo_saldo)}**.", ephemeral=True)


@bot.tree.command(description="Envia os painéis em todos os canais de fila")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def paineis(it: discord.Interaction):
    await it.response.defer(ephemeral=True)
    total = 0
    for canal in it.guild.text_channels:
        m = re.search(r"(\dv\d)-(.+)", canal.name)
        if not m:
            continue
        tipo = m.group(2).replace("-", " ").title()
        formato = f"{m.group(1)} {tipo}"
        capa = "soco" not in canal.name
        for v in VALORES:
            await canal.send(embed=montar_embed(formato, reais(v)), view=Painel(formato))
        total += 1
    await it.followup.send(f"Painéis enviados em {total} canais.", ephemeral=True)


@bot.tree.command(description="Informa sobre a entrada livre de jogadores")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def pendentes(it: discord.Interaction):
    await it.response.send_message(
        "A verificação de idade dos jogadores foi desativada. Todos podem entrar na fila e jogar sem aprovação manual.",
        ephemeral=True)


@bot.tree.command(description="Coloca a foto nos painéis já enviados")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def fotos(it: discord.Interaction):
    await it.response.defer(ephemeral=True)
    for canal in it.guild.text_channels:
        if not re.search(r"\dv\d-", canal.name):
            continue
        async for msg in canal.history(limit=50):
            if msg.author == it.guild.me and msg.embeds:
                campos = msg.embeds[0].fields
                formato = campos[0].value
                valor = campos[1].value
                jogadores = campos[-1].value if len(campos) >= 3 else "Nenhum jogador na fila."
                await msg.edit(embed=montar_embed(formato, valor, jogadores), view=Painel(formato))
    await it.followup.send("Fotos colocadas.", ephemeral=True)


@bot.tree.command(description="Dá pontos a um jogador (para testes e correções)")
@app_commands.guild_only()
async def dar_pontos(it: discord.Interaction, jogador: discord.User, quantidade: app_commands.Range[int, 1]):
    await mudar_pontos(it, jogador, -quantidade)


@bot.tree.command(description="Tira pontos de um jogador")
@app_commands.guild_only()
async def tirar_pontos(it: discord.Interaction, jogador: discord.User, quantidade: app_commands.Range[int, 1]):
    await mudar_pontos(it, jogador, quantidade)


@bot.tree.command(description="Remove um jogador do ranking")
@app_commands.guild_only()
async def remover_ranking(it: discord.Interaction, jogador: discord.User):
    await mudar_pontos(it, jogador, None)


async def mudar_pontos(it, jogador, quantidade):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    async with trava_rank:
        canal, msg, dados = await abrir_ranking(it.guild)
        chave = str(jogador.id)
        resto = 0 if quantidade is None else dados["pontos"].get(chave, 0) - quantidade
        if resto > 0:
            dados["pontos"][chave] = resto
        else:
            dados["pontos"].pop(chave, None)
        await salvar_ranking(canal, msg, dados)
    await it.followup.send(f"{jogador.mention} agora tem {max(resto, 0)} ponto(s).", ephemeral=True)


@bot.tree.command(name="meu_historico", description="Consulta suas últimas partidas, vitórias e derrotas")
@app_commands.guild_only()
async def meu_historico(it: discord.Interaction):
    await it.response.defer(ephemeral=True)
    _, _, dados = await abrir_ranking(it.guild)
    uid = str(it.user.id)
    stats = dados.get("stats", {}).get(uid, {"v": 0, "d": 0})
    total = int(stats.get("v", 0)) + int(stats.get("d", 0))
    aproveitamento = f"{int(stats.get('v', 0)) * 100 / total:.0f}%" if total else "—"
    registros = dados.get("historico_partidas", {}).get(uid, [])[-8:]
    linhas = []
    for item in reversed(registros):
        resultado = "🏆 Vitória" if item.get("resultado") == "vitoria" else "❌ Derrota"
        adversario = item.get("adversario")
        data = str(item.get("data", ""))[:16].replace("T", " ")
        linhas.append(f"{resultado} • contra <@{adversario}> • `{data}` • partida `{item.get('partida')}`")
    e = discord.Embed(title="📋 Seu histórico de partidas", color=0xE5C07B)
    e.add_field(name="Partidas", value=str(total), inline=True)
    e.add_field(name="Vitórias", value=str(stats.get("v", 0)), inline=True)
    e.add_field(name="Derrotas", value=str(stats.get("d", 0)), inline=True)
    e.add_field(name="Aproveitamento", value=aproveitamento, inline=True)
    e.add_field(name="Últimas partidas", value="\n".join(linhas) or "Nenhuma partida concluída registrada.", inline=False)
    e.set_footer(text="Histórico pessoal • Para contestar um resultado, use /contestar_partida")
    await it.followup.send(embed=e, ephemeral=True)


@bot.tree.command(description="Mostra o histórico de um jogador")
@app_commands.guild_only()
async def historico(it: discord.Interaction, jogador: discord.User):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    _, _, dados = await abrir_ranking(it.guild)
    uid = str(jogador.id)
    st = dados.get("stats", {}).get(uid, {"v": 0, "d": 0})
    total = int(st.get("v", 0)) + int(st.get("d", 0))
    taxa = f"{int(st.get('v', 0)) * 100 / total:.0f}%" if total else "—"
    e = discord.Embed(title="📋 Histórico", description=jogador.mention, color=0xE5C07B)
    for nome, valor in (("Partidas", total), ("Vitórias", st.get("v", 0)), ("Derrotas", st.get("d", 0)),
                        ("Aproveitamento", taxa), ("Pontos no ranking", dados["pontos"].get(uid, 0))):
        e.add_field(name=nome, value=str(valor), inline=True)
    registros = dados.get("historico_partidas", {}).get(uid, [])[-8:]
    linhas = []
    for item in reversed(registros):
        resultado = "🏆 Vitória" if item.get("resultado") == "vitoria" else "❌ Derrota"
        linhas.append(
            f"{resultado} • contra <@{item.get('adversario')}> • "
            f"`{str(item.get('data', ''))[:16].replace('T', ' ')}` • partida `{item.get('partida')}`"
        )
    e.add_field(name="Últimas partidas registradas", value="\n".join(linhas) or
                "Sem histórico detalhado (partidas antigas anteriores a esta atualização podem não aparecer).",
                inline=False)
    await it.followup.send(embed=e, ephemeral=True)


REGRAS = [
("⚡ Personagens", """• Apenas Alok de ativa
✅ **Permitidos:** Maxim, Moco, Laura, Kelly, Kla, Paloma, Maro, Caroline, Anitta, Leon, Jota
• Personagem errado: refazer até o fim do 2º round (0x0, 1x0, 1x1, 2x0)
• Round ganho com habilidade errada → ponto vai para o time prejudicado
• Se estava 2x0 com erro → vira 2x0 para o outro time"""),
("🐾 Pets", """❌ **Proibidos:** Drakinho, Etzin, Mandrako, Arita, Robô
• Pet errado: refazer até o fim do 2º round (0x0, 1x0, 1x1, 2x0)"""),
("⚔️ Armas", """✅ **Permitidas:** M1014 (1 por time), 2x USP, USP / G18, MP40, XM8, UMP, FAMAS, MP5, AUG (sem upar), arma atributada
⚠️ **Somente 1º round:** Mini Uzi, Desert Eagle
🧨 **Granadas:** apenas de gelo
• Usar AWM, Carapina, 12 Nova e similares para reduzir rounds = W.O.
• Full UMP & XM8 + USP/G18 → válido em todos os rounds
• No 1º round: só vale + Mini Uzi / Desert / USP / G18, outras proibidas"""),
]

REGRAS_X1 = [
("❄️ Gelo Infinito", """✅ **O que fazer**
• Ambos colocam gelo para valer
• Bater soco para valer
• Mini Uzi e Desert Eagle → somente no 1º round
• Usar 2 armas de rush iguais (ex: 2 UMP ou 2 DOZE)
• Pode matar inimigo bugado no gelo

❌ **Proibido**
• Se trancar no gelo
• Se trancar no gás (a não ser que a safe esteja pequena, com 5 segundos para acabar)
• Usar 2 armas de rush diferentes
• Matar o adversário de propósito para reduzir rounds → dar 2 rounds ou W.O.
• Se não bater soco, o X1 começa aos 00:35 após sair da base

⚠️ **Quebra de regra:** dar o round até o fim ou W.O. (pode pedir na hora ou no próximo round)"""),
("🧊 Gelo Normal", """✅ **Permitido**
• Vale 2 armas de rush
• Vale se trancar / trancar inimigo
• Pode trancar no gás
• Não precisa bater soco nem tacar gelo para começar (se combinarem bater soco → precisa tacar gelo para iniciar)"""),
("⚠️ Regras gerais", """• Quebra de regra → dar o round até o fim ou W.O.
• Situações não previstas → os jogadores entram em consenso
• Armas e personagens seguem as regras gerais do servidor
• Demais regras → consulte o canal principal de regras"""),
]


@bot.tree.command(description="Posta ou atualiza as regras")
@app_commands.guild_only()
async def regras(it: discord.Interaction):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    feitos = []
    for final, partes in (("regras", REGRAS), ("regras-1x1", REGRAS_X1)):
        canal = next((c for c in it.guild.text_channels if c.name.endswith(final)), None)
        if canal is None:
            continue
        embeds = [discord.Embed(title=t, description=d, color=0xE5C07B) for t, d in partes]
        antiga = None
        async for msg in canal.history(limit=20):
            if msg.author == it.guild.me and msg.embeds:
                antiga = msg
                break
        if antiga:
            await antiga.edit(embeds=embeds)
        else:
            await canal.send(embeds=embeds)
        feitos.append(canal.mention)
    await it.followup.send("Regras atualizadas: " + (", ".join(feitos) or "nenhum canal achado"), ephemeral=True)


@bot.tree.command(description="Coloca uma mensagem nos canais vazios do servidor")
@app_commands.guild_only()
async def preencher(it: discord.Interaction):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    feitos, falhas = await preencher_canais(it.guild)
    texto = ("Mensagem enviada em: " + ", ".join(feitos)) if feitos else "Nenhum canal vazio encontrado."
    if falhas:
        texto += "\nSem permissão em: " + ", ".join(falhas)[:1500]
    await it.followup.send(texto[:1900], ephemeral=True)


@bot.tree.command(description="Fecha os canais públicos para só o bot e a equipe escreverem")
@app_commands.guild_only()
async def fechar_canais(it: discord.Interaction):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    g = it.guild
    fechados, falhas = 0, []
    for canal in g.text_channels:
        todos = canal.overwrites_for(g.default_role)
        comunidade = canal.category and "COMUNIDADE" in canal.category.name.upper()
        if todos.view_channel is False or comunidade or canal.name.startswith(("sala-", "candidato-")):
            continue
        try:
            eu = canal.overwrites_for(g.me)
            eu.update(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
            await canal.set_permissions(g.me, overwrite=eu)
            cargo = discord.utils.get(g.roles, name=CARGO_LIDER)
            if cargo:
                lider = canal.overwrites_for(cargo)
                lider.update(send_messages=True)
                await canal.set_permissions(cargo, overwrite=lider)
            todos.update(send_messages=False)
            await canal.set_permissions(g.default_role, overwrite=todos)
            fechados += 1
        except discord.Forbidden:
            falhas.append(canal.name)
    texto = f"{fechados} canais fechados."
    if falhas:
        texto += " Sem permissão em: " + ", ".join(falhas)[:1500]
    await it.followup.send(texto, ephemeral=True)


@bot.tree.command(description="Apaga os painéis de fila e envia de novo")
@app_commands.guild_only()
async def trocar_paineis(it: discord.Interaction):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.send_message("Trocando os painéis, pode levar alguns minutos.", ephemeral=True)
    for canal in it.guild.text_channels:
        m = re.search(r"(\dv\d)-(.+)", canal.name)
        if not m:
            continue
        async for msg in canal.history(limit=100):
            if msg.author == it.guild.me and msg.embeds:
                await msg.delete()
        formato = f"{m.group(1)} {m.group(2).replace('-', ' ').title()}"
        for v in VALORES:
            await canal.send(embed=montar_embed(formato, reais(v)), view=Painel(formato))


# ===== FILA QUE SOBREVIVE AO REINÍCIO =====
async def reconstruir_filas(guild):
    # a fila já está escrita no painel (campo "Jogadores"), então basta ler de volta
    for canal in guild.text_channels:
        if not re.search(r"(\dv\d)-(.+)", canal.name):
            continue
        async for msg in canal.history(limit=100):
            if msg.author != guild.me or not msg.embeds or len(msg.embeds[0].fields) < 3:
                continue
            campos = msg.embeds[0].fields
            achou = re.fullmatch(r"(.+?) \| <@!?(\d+)>", campos[2].value.strip())
            if not achou or achou.group(1) not in modos(campos[0].value):
                continue
            async with trava:
                filas.setdefault(msg.id, (int(achou.group(2)), achou.group(1)))


# ===== SALA SEM PAGAMENTO FECHA SOZINHA =====
TEMPO_SALA_SEM_PAGAMENTO = 60 * 60     # segundos até fechar uma sala sem pagamento confirmado
AVISO_ANTES = 10 * 60                  # avisa tantos segundos antes de fechar
salas_avisadas = set()
ESPERA_ADM = 5 * 60                    # segundos sem ADM até chamar o dono e o Sub dono
CHAMADO = "🔔 Nenhum ADM aceitou esta partida ainda."
salas_sem_chamado = set()              # salas que não precisam mais ser conferidas


async def chamar_equipe_se_sem_adm(guild, canal):
    aguardando = chamado = False
    async for m in canal.history(limit=50):
        if m.author != guild.me:
            continue
        if m.content == AGUARDANDO_ADM:
            aguardando = True
        elif m.content.startswith(CHAMADO):
            chamado = True
    if chamado or not aguardando:          # já chamou antes, ou um ADM já aceitou
        salas_sem_chamado.add(canal.id)
        return
    ids = [guild.owner_id]
    cargo = discord.utils.get(guild.roles, name=CARGO_LIDER)
    if cargo:
        ids += [m.id for m in cargo.members]
    mencoes = " ".join(f"<@{i}>" for i in dict.fromkeys(ids))
    await canal.send(f"{CHAMADO} {mencoes}, podem assumir ou chamar um ADM?")
    salas_sem_chamado.add(canal.id)


async def encerrar_sala_sem_pagamento(guild, canal):
    ids = (canal.topic or "").split()[:2]
    e = discord.Embed(title="Sala encerrada por falta de pagamento", color=0xC23F3F,
                      timestamp=discord.utils.utcnow())
    e.add_field(name="Jogadores", value=" x ".join(f"<@{i}>" for i in ids) or "—", inline=False)
    e.add_field(name="Motivo", value=f"Pagamento não confirmado em {TEMPO_SALA_SEM_PAGAMENTO // 60} minutos.")
    await (await canal_historico(guild)).send(embed=e)
    espera = discord.utils.get(guild.text_channels, name="espera")
    if espera:                                             # tira o cartão "Atender" dessa sala
        async with trava:
            async for msg in espera.history(limit=100):
                rodape = msg.embeds[0].footer.text if msg.embeds and msg.embeds[0].footer else None
                if msg.author == guild.me and rodape and rodape.split()[-1] == str(canal.id):
                    await msg.delete()
                    break
    salas_avisadas.discard(canal.id)
    await canal.delete(reason="Pagamento não confirmado a tempo")


async def limpar_salas(guild):
    categoria = discord.utils.get(guild.categories, name=CATEGORIA_SALAS)
    if categoria is None:
        return
    try:
        _, _, dados = await abrir_ranking(guild)
    except DadosCorrompidos:
        return
    agora = discord.utils.utcnow()
    for canal in list(categoria.text_channels):
        if not canal.name.startswith("sala-") or canal.id in dados["salas"]:
            continue
        idade = (agora - canal.created_at).total_seconds()
        if idade >= ESPERA_ADM and canal.id not in salas_sem_chamado:
            await chamar_equipe_se_sem_adm(guild, canal)
        if "|pago" in (canal.topic or ""):
            continue
        if idade >= TEMPO_SALA_SEM_PAGAMENTO:
            await encerrar_sala_sem_pagamento(guild, canal)
        elif idade >= TEMPO_SALA_SEM_PAGAMENTO - AVISO_ANTES and canal.id not in salas_avisadas:
            salas_avisadas.add(canal.id)
            minutos = int((TEMPO_SALA_SEM_PAGAMENTO - idade) // 60) + 1
            await canal.send(f"⚠️ Esta sala será fechada em cerca de {minutos} minuto(s) se o pagamento "
                             "não for confirmado pelo dono/Sub dono.")


@tasks.loop(minutes=2)
async def limpar_salas_sem_pagamento():
    for g in bot.guilds:
        try:
            await limpar_salas(g)
        except Exception as e:
            print(f"Falha ao limpar salas sem pagamento: {e!r}")


# ===== AVISO QUANDO OS DADOS ESTÃO TRAVADOS + RESTAURAR BACKUP =====
async def responder_travado(it, nome):
    if it.guild:
        await alertar_travado(it.guild, nome)
    texto = ("🔒 O bot travou esta ação para proteger os dados (arquivo ilegível ou sumiu). "
             "A equipe já foi avisada.")
    try:
        if it.response.is_done():
            await it.followup.send(texto, ephemeral=True)
        else:
            await it.response.send_message(texto, ephemeral=True)
    except discord.HTTPException:
        pass


async def erro_view(self, it, erro, item):
    if isinstance(erro, DadosCorrompidos):
        return await responder_travado(it, erro.nome)
    traceback.print_exception(type(erro), erro, erro.__traceback__)


async def erro_modal(self, it, erro):
    if isinstance(erro, DadosCorrompidos):
        return await responder_travado(it, erro.nome)
    traceback.print_exception(type(erro), erro, erro.__traceback__)


discord.ui.View.on_error = erro_view
discord.ui.Modal.on_error = erro_modal


@bot.tree.error
async def erro_comando(it: discord.Interaction, erro):
    original = getattr(erro, "original", erro)
    if isinstance(original, DadosCorrompidos):
        return await responder_travado(it, original.nome)
    traceback.print_exception(type(erro), erro, erro.__traceback__)


@bot.tree.command(name="restaurar_backup", description="Restaura carteira, ranking ou financeiro dos ADMs")
@app_commands.guild_only()
@app_commands.describe(qual="O que restaurar")
@app_commands.choices(qual=[app_commands.Choice(name="Carteira", value="carteira"),
                            app_commands.Choice(name="Ranking", value="ranking"),
                            app_commands.Choice(name="Financeiro ADM", value="financeiro-adm"),
                            app_commands.Choice(name="Configurações da organização", value="org-config"),
                            app_commands.Choice(name="Auditoria", value="auditoria"),
                            app_commands.Choice(name="Reputação", value="reputacao"),
                            app_commands.Choice(name="Contestações", value="contestacoes")])
async def restaurar_backup(it: discord.Interaction, qual: app_commands.Choice[str]):
    if not da_equipe(it.user):
        return await it.response.send_message("Só o dono e o Sub dono.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    chave = qual.value
    achados = await backups_de(it.guild, chave)
    if not achados:
        return await it.followup.send("Não achei nenhum backup.", ephemeral=True)
    msg_backup, anexo = achados[0]
    bruto = await anexo.read()
    try:
        if not isinstance(json.loads(bruto), dict):
            raise ValueError("formato inesperado")
    except ValueError:
        return await it.followup.send("O backup mais recente também está ilegível.", ephemeral=True)
    if chave == "carteira":
        nome_canal, trava_x, nome_arquivo = "carteira-dados", trava_carteira, "carteira-reais.json"
    elif chave == "financeiro-adm":
        nome_canal, trava_x, nome_arquivo = CANAL_DADOS_ADM, trava_financeiro, "financeiro-adms.json"
    elif chave == "org-config":
        nome_canal, trava_x, nome_arquivo = "org-config-dados", trava_org, "org-config.json"
    elif chave == "auditoria":
        nome_canal, trava_x, nome_arquivo = "auditoria-dados", trava_org, "auditoria.json"
    elif chave == "reputacao":
        nome_canal, trava_x, nome_arquivo = "reputacao-dados", trava_org, "reputacao.json"
    elif chave == "contestacoes":
        nome_canal, trava_x, nome_arquivo = "contestacoes-dados", trava_org, "contestacoes.json"
    else:
        nome_canal, trava_x, nome_arquivo = "ranking-dados", trava_rank, "ranking.json"
    async with trava_x:
        canal = await canal_dados(it.guild, nome_canal)
        atual = None
        async for m in canal.history(limit=10):
            if m.author == it.guild.me and m.attachments:
                atual = m
                break
        arquivo = discord.File(io.BytesIO(bruto), nome_arquivo)
        if atual:
            await atual.edit(attachments=[arquivo])
        else:
            await canal.send(file=arquivo)
    if chave == "ranking":
        await sem_travar(painel_ranking(it.guild))
    elif chave == "financeiro-adm":
        _, _, financeiro = await abrir_financeiro_adm(it.guild)
        for adm_id in financeiro.get("adms", {}):
            await atualizar_painel_individual_adm(it.guild, adm_id)
    await it.followup.send(
        f"✅ {qual.name} restaurada do backup de {discord.utils.format_dt(msg_backup.created_at, 'f')}. "
        "O que aconteceu depois desse backup precisa ser refeito.", ephemeral=True)


# ===== GESTÃO DA ORGANIZAÇÃO: painel, auditoria, reputação e contestações =====
trava_org = asyncio.Lock()


def padrao_org():
    return {
        "manutencao": {"ativa": False, "motivo": ""},
        "config": {"fuso": "America/Sao_Paulo", "relatorio_diario": True,
                   "politica_ausencia": "A equipe deve registrar W.O. após analisar a partida."}
    }


async def abrir_json_extra(guild, nome, chave, padrao):
    return await ler_dados(guild, nome, chave, padrao)


async def salvar_json_extra(canal, msg, dados, nome_arquivo):
    bruto = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    arquivo = discord.File(io.BytesIO(bruto), filename=nome_arquivo)
    if msg:
        await msg.edit(attachments=[arquivo])
    else:
        await canal.send(file=arquivo)


async def abrir_dados_org(guild):
    canal, msg, dados = await abrir_json_extra(guild, "org-config-dados", "org-config", padrao_org())
    dados.setdefault("manutencao", {"ativa": False, "motivo": ""})
    dados.setdefault("config", {})
    dados["manutencao"].setdefault("ativa", False)
    dados["manutencao"].setdefault("motivo", "")
    dados["config"].setdefault("fuso", "America/Sao_Paulo")
    dados["config"].setdefault("relatorio_diario", True)
    dados["config"].setdefault("politica_ausencia", "A equipe deve registrar W.O. após analisar a partida.")
    return canal, msg, dados


async def abrir_auditoria(guild):
    canal, msg, dados = await abrir_json_extra(guild, "auditoria-dados", "auditoria", {"eventos": []})
    dados.setdefault("eventos", [])
    return canal, msg, dados


async def abrir_reputacao(guild):
    canal, msg, dados = await abrir_json_extra(guild, "reputacao-dados", "reputacao", {"jogadores": {}, "ocorrencias": []})
    dados.setdefault("jogadores", {})
    dados.setdefault("ocorrencias", [])
    return canal, msg, dados


async def abrir_contestacoes(guild):
    canal, msg, dados = await abrir_json_extra(guild, "contestacoes-dados", "contestacoes", {"itens": []})
    dados.setdefault("itens", [])
    return canal, msg, dados


async def registrar_auditoria(guild, autor, acao, detalhes=""):
    async with trava_org:
        canal, msg, dados = await abrir_auditoria(guild)
        dados["eventos"].append({"id": f"{int(time.time()*1000)}-{random.randint(1000,9999)}",
                                 "autor": int(autor.id), "acao": str(acao)[:100],
                                 "detalhes": str(detalhes)[:500],
                                 "data": discord.utils.utcnow().isoformat()})
        dados["eventos"] = dados["eventos"][-2000:]
        await salvar_json_extra(canal, msg, dados, "auditoria.json")


def eh_gestor(membro):
    return membro.guild_permissions.administrator or da_equipe(membro)


async def montar_painel_admin(guild):
    _, _, rank = await abrir_ranking(guild)
    _, _, carteiras = await abrir_carteiras(guild)
    _, _, fin = await abrir_financeiro_adm(guild)
    _, _, cfg = await abrir_dados_org(guild)
    _, _, cont = await abrir_contestacoes(guild)
    pendencias = sum(1 for x in cont.get("itens", []) if x.get("status") == "aberta")
    saldo_jogadores = sum(int(v) for v in carteiras.get("saldos_centavos", {}).values())
    partidas_registradas = len(rank.get("salas", []))
    pendentes_adm = sum(max(0, int(resumo_adm(fin, aid)[2]))
                        for aid in fin.get("adms", {}))
    e = discord.Embed(title="🛡️ Central administrativa", color=0xE5C07B,
                      description="Resumo operacional da organização. Use os comandos administrativos para gerenciar cada área.")
    e.add_field(name="🏆 Partidas no ranking", value=str(partidas_registradas), inline=True)
    e.add_field(name="💰 Saldo nas carteiras", value=formatar_reais_centavos(saldo_jogadores), inline=True)
    e.add_field(name="🧾 A pagar aos ADMs", value=formatar_reais_centavos(pendentes_adm), inline=True)
    e.add_field(name="📨 Contestações abertas", value=str(pendencias), inline=True)
    e.add_field(name="🛠️ Manutenção", value="ATIVA" if cfg["manutencao"].get("ativa") else "Desativada", inline=True)
    e.add_field(name="📦 Backups", value="Automáticos a cada 24 horas; retenção de 14 conjuntos.", inline=False)
    e.set_footer(text="Valores são controles internos do bot; confira os registros antes de qualquer movimentação real.")
    return e


@bot.tree.command(name="painel_admin", description="Abre a central administrativa da organização")
@app_commands.guild_only()
async def painel_admin(it: discord.Interaction):
    if not eh_gestor(it.user):
        return await it.response.send_message("Somente o dono, Sub dono ou administradores.", ephemeral=True)
    await it.response.send_message(embed=await montar_painel_admin(it.guild), ephemeral=True)
    await registrar_auditoria(it.guild, it.user, "abriu painel administrativo")


@bot.tree.command(name="modo_manutencao", description="Pausa ou libera a entrada de novas partidas")
@app_commands.guild_only()
@app_commands.describe(acao="Ativar ou desativar", motivo="Motivo exibido para a equipe")
@app_commands.choices(acao=[app_commands.Choice(name="Ativar", value="ativar"),
                            app_commands.Choice(name="Desativar", value="desativar")])
async def modo_manutencao(it: discord.Interaction, acao: app_commands.Choice[str], motivo: str = ""):
    if not da_equipe(it.user):
        return await it.response.send_message("Somente o dono ou Sub dono pode alterar a manutenção.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    async with trava_org:
        canal, msg, dados = await abrir_dados_org(it.guild)
        dados["manutencao"] = {"ativa": acao.value == "ativar", "motivo": motivo[:300]}
        await salvar_json_extra(canal, msg, dados, "org-config.json")
    await registrar_auditoria(it.guild, it.user, "modo manutenção", f"{acao.value}: {motivo}")
    await it.followup.send("🛠️ Manutenção ativada: novas entradas nas filas foram pausadas." if acao.value == "ativar"
                           else "✅ Manutenção desativada: as filas estão liberadas.", ephemeral=True)


@bot.tree.command(name="relatorio_org", description="Gera um resumo operacional e financeiro")
@app_commands.guild_only()
async def relatorio_org(it: discord.Interaction):
    if not eh_gestor(it.user):
        return await it.response.send_message("Somente a equipe administrativa.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    _, _, rank = await abrir_ranking(it.guild)
    _, _, carteira = await abrir_carteiras(it.guild)
    _, _, fin = await abrir_financeiro_adm(it.guild)
    _, _, rep = await abrir_reputacao(it.guild)
    _, _, cont = await abrir_contestacoes(it.guild)
    abertas = sum(1 for x in cont["itens"] if x.get("status") == "aberta")
    linhas = [f"**Vitórias no ranking:** {sum(int(v) for v in rank.get('pontos', {}).values())}",
              f"**Partidas com registro:** {len(rank.get('salas', []))}",
              f"**Saldo total nas carteiras:** {formatar_reais_centavos(sum(int(v) for v in carteira.get('saldos_centavos', {}).values()))}",
              f"**ADMs cadastrados no financeiro:** {len(fin.get('adms', {}))}",
              f"**Pagamentos de ADM registrados:** {len(fin.get('pagamentos', []))}",
              f"**Ocorrências de reputação:** {len(rep.get('ocorrencias', []))}",
              f"**Contestações abertas:** {abertas}",
              "\n*O relatório é um resumo interno; não substitui extrato bancário ou conciliação contábil.*"]
    e = discord.Embed(title="📊 Relatório da organização", description="\n".join(linhas), color=0xE5C07B,
                      timestamp=discord.utils.utcnow())
    await it.followup.send(embed=e, ephemeral=True)
    await registrar_auditoria(it.guild, it.user, "gerou relatório da organização")



# ===== VERIFICAÇÃO DE TELA PELO GOOGLE MEET =====
# Configure no ambiente: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET e GOOGLE_REFRESH_TOKEN.
# O token precisa ter o escopo https://www.googleapis.com/auth/meetings.space.created.
def _criar_reuniao_google_meet():
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("GOOGLE_REFRESH_TOKEN", "").strip()
    if not all((client_id, client_secret, refresh_token)):
        raise RuntimeError(
            "Integração Google Meet não configurada. Faltam GOOGLE_CLIENT_ID, "
            "GOOGLE_CLIENT_SECRET ou GOOGLE_REFRESH_TOKEN."
        )

    dados_token = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req_token = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=dados_token,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req_token, timeout=20) as resposta:
        token_json = json.loads(resposta.read().decode("utf-8"))
    access_token = token_json.get("access_token")
    if not access_token:
        raise RuntimeError("Google não retornou um token de acesso válido.")

    req_meet = urllib.request.Request(
        "https://meet.googleapis.com/v2/spaces",
        data=b"{}",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req_meet, timeout=25) as resposta:
        meet_json = json.loads(resposta.read().decode("utf-8"))
    link = meet_json.get("meetingUri")
    if not link:
        raise RuntimeError("A API do Google Meet não retornou o link da reunião.")
    return link


@bot.tree.command(name="meet", description="Solicita uma verificação de tela pelo Google Meet nesta partida")
@app_commands.guild_only()
async def meet(it: discord.Interaction):
    if not it.channel or not isinstance(it.channel, discord.TextChannel) or not it.channel.name.startswith("sala-"):
        return await it.response.send_message(
            "Use `/meet` dentro do canal da sua partida.", ephemeral=True
        )

    partes_topico = (it.channel.topic or "").split()
    ids_jogadores = partes_topico[:2]
    if len(ids_jogadores) < 2 or not all(x.isdigit() for x in ids_jogadores):
        return await it.response.send_message(
            "Não consegui identificar os jogadores desta partida. Avise a administração.", ephemeral=True
        )

    eh_jogador = str(it.user.id) in ids_jogadores
    eh_equipe_partida = da_equipe(it.user) or bool(
        discord.utils.get(getattr(it.user, "roles", []), name=CARGO_ADM)
    )
    if not eh_jogador and not eh_equipe_partida:
        return await it.response.send_message(
            "Somente os jogadores desta partida ou a equipe responsável podem solicitar a verificação.",
            ephemeral=True,
        )

    if "|pago" not in (it.channel.topic or ""):
        return await it.response.send_message(
            "🔒 O `/meet` fica disponível depois que o dono ou Sub dono confirmar os pagamentos.",
            ephemeral=True,
        )

    # Um link exclusivo por partida evita múltiplas reuniões e abuso do comando.
    topico = it.channel.topic or ""
    existente = re.search(r"(?:^|\s)meet=(https://meet\.google\.com/[^\s]+)", topico)
    if existente:
        link = existente.group(1)
        await it.response.send_message(
            f"Já existe uma reunião exclusiva para esta partida: {link}", ephemeral=True
        )
        return

    await it.response.defer(ephemeral=True, thinking=True)
    try:
        link = await asyncio.to_thread(_criar_reuniao_google_meet)
    except urllib.error.HTTPError as erro:
        detalhe = erro.read().decode("utf-8", "replace")[:500]
        print(f"Google Meet HTTP {erro.code}: {detalhe}")
        return await it.followup.send(
            "Não consegui criar a reunião no Google Meet. A integração pode estar sem autorização "
            "ou com a API desativada. Avise a administração.", ephemeral=True
        )
    except Exception as erro:
        print(f"Falha ao criar reunião Google Meet: {erro!r}")
        return await it.followup.send(
            "A criação do Meet ainda não está configurada. A administração precisa cadastrar "
            "as credenciais do Google antes de usar este recurso.", ephemeral=True
        )

    # Salva o link no tópico do canal para impedir duplicidade mesmo após reiniciar o bot.
    novo_topico = (topico + f" meet={link}")[:1024]
    try:
        await it.channel.edit(topic=novo_topico, reason=f"Reunião Meet solicitada por {it.user}")
    except discord.HTTPException:
        # Não publica link se não conseguir persistir o bloqueio anti-duplicidade.
        return await it.followup.send(
            "A reunião foi criada, mas não consegui registrar o link com segurança. "
            "Não tente novamente; avise a administração.", ephemeral=True
        )

    mentions = " ".join(f"<@{uid}>" for uid in ids_jogadores)
    embed = discord.Embed(
        title="📺 Transmissão — Google Meet",
        color=0x2EAD72,
        description=(
            "Para transmitir pelo celular, abra o link no aplicativo Google Meet.\n\n"
            "1. Toque no link e entre na reunião.\n"
            "2. Entre como convidado, se essa opção estiver disponível.\n"
            "3. Toque em **Compartilhar tela** e confirme o compartilhamento.\n\n"
            f"**Link exclusivo desta partida:**\n{link}\n\n"
            "A verificação deve ser acompanhada por um ADM. Compartilhe somente a tela necessária "
            "à análise e feche informações pessoais antes de iniciar."
        ),
    )
    embed.set_footer(text="Uma reunião por partida • Não reutilizar em outras partidas")
    await it.channel.send(content=f"{mentions} — verificação de tela solicitada por {it.user.mention}.", embed=embed)
    await registrar_auditoria(it.guild, it.user, "solicitou verificação Google Meet", it.channel.name)
    await it.followup.send("✅ Reunião criada e enviada aos jogadores desta partida.", ephemeral=True)


@bot.tree.command(name="contestar_partida", description="Abre uma contestação sobre uma partida")
@app_commands.guild_only()
@app_commands.describe(partida="ID do canal ou número da partida", motivo="Explique o que aconteceu")
async def contestar_partida(it: discord.Interaction, partida: str, motivo: app_commands.Range[str, 8, 800]):
    await it.response.defer(ephemeral=True)
    async with trava_org:
        canal, msg, dados = await abrir_contestacoes(it.guild)
        item_id = f"C{int(time.time())}-{random.randint(100,999)}"
        item = {"id": item_id, "autor": int(it.user.id), "partida": partida[:100],
                "motivo": motivo, "status": "aberta", "criada_em": discord.utils.utcnow().isoformat(),
                "resolvida_por": None, "resolucao": None}
        dados["itens"].append(item)
        await salvar_json_extra(canal, msg, dados, "contestacoes.json")
    try:
        equipe = await canal_equipe(it.guild, "contestacoes")
        await equipe.send(f"📨 Nova contestação **{item_id}** de {it.user.mention}\nPartida: `{partida}`\nMotivo: {motivo}")
    except discord.HTTPException:
        pass
    await it.followup.send(f"Sua contestação foi registrada com o protocolo **{item_id}**. A equipe irá analisar.", ephemeral=True)


@bot.tree.command(name="resolver_contestacao", description="Registra a decisão de uma contestação")
@app_commands.guild_only()
@app_commands.describe(protocolo="Código informado ao jogador", decisao="Decisão e justificativa")
async def resolver_contestacao(it: discord.Interaction, protocolo: str, decisao: app_commands.Range[str, 5, 500]):
    if not da_equipe(it.user):
        return await it.response.send_message("Somente o dono ou Sub dono pode resolver contestações.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    async with trava_org:
        canal, msg, dados = await abrir_contestacoes(it.guild)
        item = next((x for x in dados["itens"] if x.get("id") == protocolo), None)
        if not item:
            return await it.followup.send("Protocolo não encontrado.", ephemeral=True)
        if item.get("status") != "aberta":
            return await it.followup.send("Essa contestação já foi resolvida.", ephemeral=True)
        item.update(status="resolvida", resolvida_por=int(it.user.id), resolucao=decisao,
                    resolvida_em=discord.utils.utcnow().isoformat())
        await salvar_json_extra(canal, msg, dados, "contestacoes.json")
    await registrar_auditoria(it.guild, it.user, "resolveu contestação", f"{protocolo}: {decisao}")
    membro = it.guild.get_member(item["autor"])
    if membro:
        try:
            await membro.send(f"📨 Sua contestação **{protocolo}** foi analisada.\nDecisão: {decisao}")
        except discord.HTTPException:
            pass
    await it.followup.send(f"Contestação {protocolo} resolvida.", ephemeral=True)


@bot.tree.command(name="registrar_ocorrencia", description="Registra W.O., abandono ou conduta inadequada")
@app_commands.guild_only()
@app_commands.describe(jogador="Jogador envolvido", tipo="Tipo de ocorrência", motivo="Justificativa")
@app_commands.choices(tipo=[app_commands.Choice(name="Abandono / não comparecimento", value="abandono"),
                            app_commands.Choice(name="Conduta inadequada", value="conduta"),
                            app_commands.Choice(name="W.O. confirmado", value="wo"),
                            app_commands.Choice(name="Advertência", value="advertencia")])
async def registrar_ocorrencia(it: discord.Interaction, jogador: discord.Member,
                               tipo: app_commands.Choice[str], motivo: app_commands.Range[str, 5, 400]):
    if not eh_gestor(it.user) and not discord.utils.get(it.user.roles, name=CARGO_ADM):
        return await it.response.send_message("Somente a equipe pode registrar ocorrências.", ephemeral=True)
    await it.response.defer(ephemeral=True)
    async with trava_org:
        canal, msg, dados = await abrir_reputacao(it.guild)
        pontos = {"abandono": -2, "wo": -2, "conduta": -3, "advertencia": -1}[tipo.value]
        uid = str(jogador.id)
        perfil = dados["jogadores"].setdefault(uid, {"pontuacao": 0, "ocorrencias": 0})
        perfil["pontuacao"] = int(perfil.get("pontuacao", 0)) + pontos
        perfil["ocorrencias"] = int(perfil.get("ocorrencias", 0)) + 1
        dados["ocorrencias"].append({"jogador": jogador.id, "tipo": tipo.value, "pontos": pontos,
                                     "motivo": motivo, "autor": it.user.id,
                                     "data": discord.utils.utcnow().isoformat()})
        dados["ocorrencias"] = dados["ocorrencias"][-3000:]
        await salvar_json_extra(canal, msg, dados, "reputacao.json")
    await registrar_auditoria(it.guild, it.user, "registrou ocorrência", f"{jogador.id}: {tipo.value} - {motivo}")
    await it.followup.send(f"Ocorrência registrada para {jogador.mention}. Pontuação atual: {perfil['pontuacao']}.", ephemeral=True)


@bot.tree.command(name="reputacao_jogador", description="Consulta a reputação de um jogador")
@app_commands.guild_only()
async def reputacao_jogador(it: discord.Interaction, jogador: discord.Member):
    _, _, dados = await abrir_reputacao(it.guild)
    perfil = dados["jogadores"].get(str(jogador.id), {"pontuacao": 0, "ocorrencias": 0})
    e = discord.Embed(title=f"⭐ Reputação — {jogador.display_name}", color=0xE5C07B)
    e.add_field(name="Pontuação", value=str(perfil.get("pontuacao", 0)), inline=True)
    e.add_field(name="Ocorrências", value=str(perfil.get("ocorrencias", 0)), inline=True)
    e.set_footer(text="A pontuação é um indicador interno, não uma punição automática.")
    await it.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="estatisticas_adm", description="Mostra o desempenho financeiro e operacional dos ADMs")
@app_commands.guild_only()
async def estatisticas_adm(it: discord.Interaction, adm: discord.Member | None = None):
    if not eh_gestor(it.user):
        return await it.response.send_message("Somente a equipe administrativa.", ephemeral=True)
    _, _, dados = await abrir_financeiro_adm(it.guild)
    alvos = [str(adm.id)] if adm else list(dados.get("adms", {}).keys())
    linhas = []
    for aid in alvos:
        partidas = [p for p in dados.get("partidas", [])
                    if str(p.get("adm_id")) == aid and p.get("status", "pendente") != "revertida"
                    and not str(p.get("id", "")).startswith(("estorno-", "recredito-"))]
        total_gerado = sum(int(p.get("valor_centavos", 0)) for p in partidas)
        pagas = [pg for pg in dados.get("pagamentos", []) if str(pg.get("adm_id")) == aid]
        total_pago = sum(int(pg.get("total_centavos", pg.get("total", 0))) for pg in pagas)
        pendente = max(0, total_gerado - total_pago)
        linhas.append(f"<@{aid}> — **{len(partidas)} APs** | Gerado: {formatar_reais_centavos(total_gerado)} | Pago: {formatar_reais_centavos(total_pago)} | Pendente: {formatar_reais_centavos(pendente)}")
    e = discord.Embed(title="📈 Desempenho dos ADMs", description="\n".join(linhas) or "Nenhum ADM com registro financeiro.", color=0xE5C07B)
    await it.response.send_message(embed=e, ephemeral=True)
    await registrar_auditoria(it.guild, it.user, "consultou estatísticas dos ADMs", str(adm.id) if adm else "todos")


@bot.tree.command(name="auditoria_admin", description="Consulta as últimas ações administrativas")
@app_commands.guild_only()
@app_commands.describe(quantidade="Quantidade de eventos, até 20")
async def auditoria_admin(it: discord.Interaction, quantidade: app_commands.Range[int, 1, 20] = 10):
    if not eh_gestor(it.user):
        return await it.response.send_message("Somente a equipe administrativa.", ephemeral=True)
    _, _, dados = await abrir_auditoria(it.guild)
    eventos = dados.get("eventos", [])[-quantidade:]
    linhas = [f"`{x.get('data','')[:16].replace('T',' ')}` <@{x.get('autor')}> — **{x.get('acao')}** {x.get('detalhes','')}" for x in reversed(eventos)]
    e = discord.Embed(title="🧾 Auditoria administrativa", description="\n".join(linhas) or "Nenhum evento registrado.", color=0xE5C07B)
    await it.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="config_relatorio", description="Ativa ou desativa o relatório diário automático")
@app_commands.guild_only()
@app_commands.describe(acao="Ativar ou desativar o relatório diário")
@app_commands.choices(acao=[app_commands.Choice(name="Ativar", value="ativar"),
                            app_commands.Choice(name="Desativar", value="desativar")])
async def config_relatorio(it: discord.Interaction, acao: app_commands.Choice[str]):
    if not da_equipe(it.user):
        return await it.response.send_message("Somente o dono ou Sub dono pode alterar isso.", ephemeral=True)
    async with trava_org:
        canal, msg, dados = await abrir_dados_org(it.guild)
        dados["config"]["relatorio_diario"] = acao.value == "ativar"
        await salvar_json_extra(canal, msg, dados, "org-config.json")
    await registrar_auditoria(it.guild, it.user, "configurou relatório diário", acao.value)
    await it.response.send_message("Relatório diário ativado." if acao.value == "ativar" else "Relatório diário desativado.", ephemeral=True)


@tasks.loop(minutes=1)
async def relatorios_diarios():
    from zoneinfo import ZoneInfo
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    if agora.hour != 21:
        return
    chave_dia = agora.strftime("%Y-%m-%d")
    for guild in bot.guilds:
        try:
            async with trava_org:
                canal_dados_org, msg_dados, cfg = await abrir_dados_org(guild)
                if not cfg.get("config", {}).get("relatorio_diario", True):
                    continue
                if cfg.get("ultimo_relatorio") == chave_dia:
                    continue
                cfg["ultimo_relatorio"] = chave_dia
                await salvar_json_extra(canal_dados_org, msg_dados, cfg, "org-config.json")
            canal = await canal_equipe(guild, "relatorio-diario")
            await canal.send(embed=await montar_painel_admin(guild))
        except Exception as erro:
            print(f"Falha no relatório diário: {erro!r}")


# ===== REVEZAMENTO ENTRE DOIS CELULARES (só um fica com o bot ligado) =====
CANAL_LIDER = "lider-bot"   # canal escondido onde os dois combinam quem manda
TTL = 30                    # segundos sem sinal do líder = considerado caído
BATIDA = 10                 # de quanto em quanto tempo o líder avisa que está vivo
ESPERA = 8                  # de quanto em quanto tempo o reserva confere
SORTEIO = 4                 # sorteio: cada um espera de 0 a 4 s antes de tentar assumir
CONFIRMA = 4                # depois de assumir, espera e confere se ninguém passou na frente
ID = f"{os.getenv('NOME_HOST', 'host')}-{random.randint(1000, 9999)}"


def texto_lider(dono):
    return json.dumps({"dono": dono, "ts": int(time.time())})


async def achar_canal_lider(cli):
    async for g in cli.fetch_guilds(limit=1):
        guild = await cli.fetch_guild(g.id)
        for c in await guild.fetch_channels():
            if c.name == CANAL_LIDER:
                return c
        eu = await guild.fetch_member(cli.user.id)
        return await guild.create_text_channel(CANAL_LIDER, overwrites={
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            eu: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                            read_message_history=True)})
    raise RuntimeError("O bot não está em nenhum servidor.")


async def ler_lider(cli, canal):
    # devolve (mensagem, dono, idade em segundos); a hora vem do Discord, não do celular
    async for msg in canal.history(limit=5):
        if msg.author.id == cli.user.id:
            try:
                dono = json.loads(msg.content).get("dono")
            except (ValueError, AttributeError):
                dono = None
            idade = (discord.utils.utcnow() - (msg.edited_at or msg.created_at)).total_seconds()
            return msg, dono, idade
    return None, None, 0


async def dormir(seg, parar):
    try:
        await asyncio.wait_for(parar.wait(), seg)
    except asyncio.TimeoutError:
        pass


async def tentar_assumir(cli, canal, parar):
    await dormir(random.uniform(0, SORTEIO), parar)      # o sorteio: quem acordar primeiro tenta primeiro
    if parar.is_set():
        return None
    msg, dono, idade = await ler_lider(cli, canal)
    if dono is not None and idade < TTL:
        return None                                      # já existe um líder vivo
    if msg:
        await msg.edit(content=texto_lider(ID))
    else:
        await canal.send(texto_lider(ID))
    await dormir(CONFIRMA, parar)
    msg, dono, _ = await ler_lider(cli, canal)           # confere se ninguém passou na frente
    return msg if dono == ID else None


async def bater(cli, canal):
    msg, dono, _ = await ler_lider(cli, canal)
    if dono != ID:
        return False
    await msg.edit(content=texto_lider(ID))
    return True


async def batida(cli, canal, perdi):
    ultimo_ok = time.monotonic()
    while True:
        await asyncio.sleep(BATIDA)
        try:
            if not await asyncio.wait_for(bater(cli, canal), BATIDA):
                print(f"[{ID}] outro host assumiu, saindo")
                perdi.set()
                return
            ultimo_ok = time.monotonic()
        except Exception as e:
            print(f"[{ID}] falha ao avisar que estou vivo: {e!r}")
            if time.monotonic() - ultimo_ok >= TTL - BATIDA:
                print(f"[{ID}] sem conexão há muito tempo, saindo")
                perdi.set()
                return


async def liberar(cli, canal):
    try:
        msg, dono, _ = await ler_lider(cli, canal)
        if msg and dono == ID:
            await msg.edit(content=texto_lider(None))    # libera na hora para o outro assumir
    except Exception as e:
        print(f"[{ID}] não consegui liberar a vaga: {e!r}")


async def principal():
    discord.utils.setup_logging()
    cli = discord.Client(intents=discord.Intents.none())  # só para conversar com a API, não liga o bot
    await cli.login(TOKEN)
    parar, perdi = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, parar.set)
        except NotImplementedError:
            pass
    canal = await achar_canal_lider(cli)

    print(f"[{ID}] em espera, aguardando a vez de assumir...")
    assumiu = False
    while not parar.is_set():
        if await tentar_assumir(cli, canal, parar):
            assumiu = True
            break
        await dormir(ESPERA, parar)
    if parar.is_set():
        if assumiu:
            await liberar(cli, canal)
        await cli.close()
        return 0

    print(f"[{ID}] 👑 virei o líder, ligando o bot")
    t_bot = asyncio.create_task(bot.start(TOKEN))
    t_bat = asyncio.create_task(batida(cli, canal, perdi))
    t_parar = asyncio.create_task(parar.wait())
    t_perdi = asyncio.create_task(perdi.wait())
    await asyncio.wait({t_bot, t_parar, t_perdi}, return_when=asyncio.FIRST_COMPLETED)

    codigo = 0                       # 0 = você mandou parar (Ctrl+C)
    if perdi.is_set():
        bot.perdeu_lideranca = True  # o novo líder cuida do status, não escrevo "offline"
        codigo = 3
    elif not parar.is_set():
        codigo = 1                   # o bot caiu sozinho
        if t_bot.done() and not t_bot.cancelled() and t_bot.exception():
            print(f"[{ID}] o bot caiu: {t_bot.exception()!r}")
    for t in (t_bat, t_parar, t_perdi):
        t.cancel()
    await bot.close()
    await asyncio.gather(t_bot, return_exceptions=True)
    if not perdi.is_set():
        await liberar(cli, canal)
    await cli.close()
    return codigo


if __name__ == "__main__":
    sys.exit(asyncio.run(principal()))
