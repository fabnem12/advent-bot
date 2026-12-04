"""Discord advent calendar bot. Commands are in English, user-facing text in French."""

import hashlib
import logging
import mimetypes
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, time
from functools import partial
from pathlib import Path
from typing import cast

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from advent_bot import store

log = logging.getLogger("advent_bot")
Day = app_commands.Range[int, 1, 24]


@dataclass(frozen=True)
class Config:
    token: str
    admin_user_id: int
    admin_guild_id: int
    admin_channel_id: int
    default_send_time: str
    reminder_time: time
    data_dir: Path
    doors_dir: Path
    import_channel_id: int | None
    import_skip_thread_ids: frozenset[int]

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ
        reminder = store.parse_time(e.get("REMINDER_TIME", "15:00"))
        return cls(
            token=e["DISCORD_TOKEN"],
            admin_user_id=int(e["ADMIN_USER_ID"]),
            admin_guild_id=int(e["ADMIN_GUILD_ID"]),
            admin_channel_id=int(e["ADMIN_CHANNEL_ID"]),
            default_send_time=store.parse_time(e.get("DEFAULT_SEND_TIME", "15:00")),
            reminder_time=time.fromisoformat(reminder).replace(tzinfo=UTC),
            data_dir=Path(e.get("DATA_DIR", "data")),
            doors_dir=Path(e.get("DOORS_DIR", "images/doors")),
            import_channel_id=int(e["IMPORT_CHANNEL_ID"]) if e.get("IMPORT_CHANNEL_ID") else None,
            import_skip_thread_ids=frozenset(
                int(x) for x in e.get("IMPORT_SKIP_THREAD_IDS", "").split(",") if x.strip()
            ),
        )


IMAGES_PER_MESSAGE = 5
# Per-file upload limit for bots without boosts (10 MiB), with a little margin.
MAX_UPLOAD = int(9.5 * 1024 * 1024)


def bot_of(interaction: discord.Interaction) -> "AdventBot":
    return cast(AdventBot, interaction.client)


# --- the door button (survives restarts thanks to DynamicItem) ----------------


class OpenDoor(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    # owner is optional so buttons sent before it existed ("open:<day>") keep working.
    template=r"open:(?P<day>\d+)(?::(?P<owner>\d+))?",
):
    def __init__(self, day: int, owner: int | None, opened: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label=f"Case {day} ouverte" if opened else f"Ouvrir la case {day}",
                emoji="🎁",
                style=discord.ButtonStyle.secondary if opened else discord.ButtonStyle.danger,
                custom_id=f"open:{day}:{owner}" if owner else f"open:{day}",
                disabled=opened,
            )
        )
        self.day = day
        self.owner = owner

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> "OpenDoor":
        return cls(int(match["day"]), int(match["owner"]) if match["owner"] else None)

    async def callback(self, interaction: discord.Interaction) -> None:
        await bot_of(interaction).open_door(interaction, self.day, self.owner)


def door_view(day: int, owner: int | None, opened: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(OpenDoor(day, owner, opened))
    return view


# --- bot ---------------------------------------------------------------------


class AdventBot(discord.Client):
    def __init__(self, cfg: Config) -> None:
        intents = discord.Intents.default()
        # Privileged: without it Discord hides attachments of other users' messages,
        # which /day import needs. Enable "Message Content Intent" in the Developer Portal.
        intents.message_content = True
        super().__init__(intents=intents)
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = store.connect(str(cfg.data_dir / "advent.db"))
        self.tree = app_commands.CommandTree(self)
        self.tree.on_error = self.on_command_error

    async def setup_hook(self) -> None:
        self.add_dynamic_items(OpenDoor)
        admin_guild = discord.Object(self.cfg.admin_guild_id)
        for cmd in (ReceiverGroup(), DayGroup(), status):
            self.tree.add_command(cmd, guild=admin_guild)
        self.tree.add_command(mytime)
        await self.tree.sync(guild=admin_guild)
        await self.tree.sync()
        self.remind.change_interval(time=self.cfg.reminder_time)
        self.deliver.start()
        self.remind.start()

    async def notify(self, message: str) -> None:
        # Never raises: an exception escaping a tasks.loop cancels it for good,
        # so a broken admin channel must not stop deliveries.
        try:
            channel = self.get_channel(self.cfg.admin_channel_id) or await self.fetch_channel(
                self.cfg.admin_channel_id
            )
            assert isinstance(channel, discord.abc.Messageable)
            await channel.send(message)
        except Exception:
            log.exception("Admin notification failed: %s", message)

    async def on_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if interaction.type is discord.InteractionType.autocomplete:
            log.warning("Autocomplete failed: %s", error)  # can't answer it with a message
            return
        if isinstance(error, app_commands.CheckFailure):
            msg = "⛔ Tu n'as pas le droit d'utiliser cette commande."
        else:
            log.exception("Command failed", exc_info=error)
            msg = f"❌ Erreur : {error}"
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    # --- delivery ------------------------------------------------------------

    async def destination(self, user_id: int) -> tuple[discord.abc.Messageable, str]:
        """Where a receiver's doors go, and the prefix to use (a ping in a channel)."""
        row = store.get_receiver(self.db, user_id)
        if row and row["channel_id"]:
            channel = self.get_channel(row["channel_id"]) or await self.fetch_channel(
                row["channel_id"]
            )
            assert isinstance(channel, discord.abc.Messageable)
            return channel, f"<@{user_id}> "
        return await self.fetch_user(user_id), ""

    async def send_door(self, user_id: int, day: int) -> None:
        dest, ping = await self.destination(user_id)
        door = self.cfg.doors_dir / f"day-{day:02d}.png"
        files = [discord.File(door)] if door.exists() else []
        await dest.send(
            f"{ping}🎄 Bonjour ! La case **{day}** de ton calendrier de l'Avent t'attend…",
            files=files,
            view=door_view(day, user_id),
        )

    @tasks.loop(minutes=1)
    async def deliver(self) -> None:
        now = datetime.now(UTC)
        for user_id, day in store.due(self.db, now):
            try:
                await self.send_door(user_id, day)
            except Exception as e:
                # Catch everything: an exception escaping a tasks.loop would stop all deliveries.
                log.exception("Delivery of day %s to %s failed", day, user_id)
                await self.notify(f"❌ Impossible d'envoyer la case {day} à <@{user_id}> : {e}")
            # Marked even on failure to avoid retrying every minute; resend with /day send.
            store.mark_sent(self.db, user_id, day, now)

    @deliver.before_loop
    async def _before_deliver(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(time=time(15, tzinfo=UTC))  # real time set in setup_hook
    async def remind(self) -> None:
        items = store.missing(self.db, datetime.now(UTC).date())
        if items:
            lines = [
                f"• Case {day} pour **{name}** "
                + ("(aujourd'hui !)" if left == 0 else f"(dans {left} j)")
                for name, day, left in items
            ]
            await self.notify("📭 **Contenu manquant :**\n" + "\n".join(lines))

    @remind.before_loop
    async def _before_remind(self) -> None:
        await self.wait_until_ready()

    async def save_image(self, attachment: discord.Attachment, user_id: int, day: int) -> bool:
        """Download an attachment for good (Discord URLs expire) and add it to the day.

        Named after the attachment ID, so re-running an import never duplicates an image."""
        folder = self.cfg.data_dir / "content" / str(user_id)
        folder.mkdir(parents=True, exist_ok=True)
        suffix = Path(attachment.filename).suffix.lower() or ".png"
        path = folder / f"{day:02d}-{attachment.id}{suffix}"
        if not path.exists():
            await attachment.save(path)
        return store.add_image(self.db, user_id, day, str(path))

    async def save_image_url(self, url: str, user_id: int, day: int) -> tuple[bool, int]:
        """Download an image posted as a link; returns (new, size in bytes).

        Named after a hash of the link, so re-running an import never duplicates it."""
        folder = self.cfg.data_dir / "content" / str(user_id)
        folder.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(url.split("?")[0].encode()).hexdigest()[:16]
        existing = next(folder.glob(f"{day:02d}-url-{key}.*"), None)
        if existing is None:
            async with aiohttp.ClientSession() as session, session.get(url) as resp:
                resp.raise_for_status()
                data = await resp.read()
                ctype = resp.headers.get("Content-Type", "")
            ext = (
                mimetypes.guess_extension(ctype.split(";")[0])
                or Path(url.split("?")[0]).suffix.lower()
                or ".png"
            )
            existing = folder / f"{day:02d}-url-{key}{ext}"
            existing.write_bytes(data)
        new = store.add_image(self.db, user_id, day, str(existing))
        return new, existing.stat().st_size

    # --- opening ---------------------------------------------------------------

    async def send_content(
        self, send: Callable[..., Awaitable[object]], user_id: int, day: int, row: sqlite3.Row
    ) -> None:
        """Post a day's text and images, IMAGES_PER_MESSAGE images per message."""
        parts = [f"🎉 **Case {day}**"]
        if row["text"]:
            parts.append(row["text"])
        if row["url"]:
            parts.append(row["url"])
        paths = [p for p in store.images(self.db, user_id, day) if Path(p).exists()]
        groups = [
            paths[i : i + IMAGES_PER_MESSAGE] for i in range(0, len(paths), IMAGES_PER_MESSAGE)
        ] or [[]]
        for i, group in enumerate(groups):
            await send_images(send, "\n".join(parts) if i == 0 else None, group)

    async def open_door(
        self, interaction: discord.Interaction, day: int, owner: int | None
    ) -> None:
        uid = interaction.user.id
        if (owner is not None and owner != uid) or store.get_delivery(self.db, uid, day) is None:
            await interaction.response.send_message(
                "🤔 Cette case n'est pas pour toi.", ephemeral=True
            )
            return
        row = store.get_content(self.db, uid, day)
        if row is None:
            await interaction.response.send_message(
                "⏳ Le contenu de cette case n'est pas encore prêt, reviens un peu plus tard !",
                ephemeral=True,
            )
            await self.notify(f"⚠️ <@{uid}> a voulu ouvrir la case {day}, mais elle est vide !")
            return
        # Defer first: uploading a big image could exceed Discord's 3 s reply deadline.
        await interaction.response.defer()
        first = store.mark_opened(self.db, uid, day, datetime.now(UTC))
        channel = interaction.channel
        # "… est en train d'écrire" while the images upload (DMs and server channels alike).
        typing = channel.typing() if isinstance(channel, discord.abc.Messageable) else nullcontext()
        async with typing:
            await self.send_content(interaction.followup.send, uid, day, row)
        if interaction.message:
            await interaction.message.edit(view=door_view(day, uid, opened=True))
        receiver = store.get_receiver(self.db, uid)
        # In a channel the opening is visible to everyone there; only DM openings are reported.
        if first and not (receiver and receiver["channel_id"]):
            await self.notify(
                f"🎁 **{interaction.user.display_name}** a ouvert la case {day} "
                f"({datetime.now(UTC):%H:%M} UTC)."
            )


# --- commands ----------------------------------------------------------------


def is_admin(interaction: discord.Interaction) -> bool:
    return interaction.user.id == bot_of(interaction).cfg.admin_user_id


async def receiver_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return [
        app_commands.Choice(name=r["name"], value=str(r["user_id"]))
        for r in store.receivers(bot_of(interaction).db)
        if current.lower() in r["name"].lower()
    ][:25]


def receiver_id(interaction: discord.Interaction, value: str) -> int:
    """Resolve the receiver option (autocomplete ID, mention or raw ID)."""
    uid = store.parse_user_id(value)
    if uid is None or store.get_receiver(bot_of(interaction).db, uid) is None:
        raise app_commands.AppCommandError("destinataire inconnu.")
    return uid


def check_time(value: str) -> str:
    try:
        return store.parse_time(value)
    except ValueError:
        raise app_commands.AppCommandError("heure invalide, format attendu HH:MM (UTC).") from None


async def send_images(
    send: Callable[..., Awaitable[object]], text: str | None, paths: list[str]
) -> None:
    """Send one message; if Discord says it is too large (413), split it in two and retry."""
    kwargs: dict[str, object] = {"files": [discord.File(p) for p in paths]}
    if text:
        kwargs["content"] = text
    try:
        await send(**kwargs)
    except discord.HTTPException as e:
        if e.status != 413 or len(paths) <= 1:
            raise
        mid = len(paths) // 2
        await send_images(send, text, paths[:mid])
        await send_images(send, None, paths[mid:])


def delete_files(paths: list[str]) -> None:
    for p in paths:
        Path(p).unlink(missing_ok=True)


def where(channel_id: int | None) -> str:
    return f"dans <#{channel_id}>" if channel_id else "en MP"


async def resolve_channel(
    bot: "AdventBot", value: str
) -> discord.TextChannel | discord.Thread | discord.VoiceChannel:
    """Fetch a guild text channel from a link, #mention or ID, or raise a French error."""
    cid = store.parse_channel_id(value)
    try:
        if cid is None:
            raise ValueError
        channel = bot.get_channel(cid) or await bot.fetch_channel(cid)
    except (ValueError, discord.HTTPException):
        raise app_commands.AppCommandError("salon introuvable ou inaccessible au bot.") from None
    if not isinstance(channel, discord.TextChannel | discord.Thread | discord.VoiceChannel):
        raise app_commands.AppCommandError("ce salon n'est pas un salon textuel de serveur.")
    return channel


class AdminGroup(app_commands.Group):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return is_admin(interaction)  # False -> CheckFailure -> French refusal


# default_permissions=Permissions() -> hidden from everyone except server administrators.
# Discord offers no per-user visibility to bots; is_admin() still enforces ADMIN_USER_ID.
ADMIN_ONLY = discord.Permissions()


class ReceiverGroup(
    AdminGroup,
    name="receiver",
    description="Gérer les destinataires",
    default_permissions=ADMIN_ONLY,
):
    @app_commands.command(description="Ajouter un destinataire")
    @app_commands.describe(
        user="Mention (@pseudo) ou ID Discord",
        time="Heure d'envoi HH:MM UTC",
        channel="Salon où poster les cases avec une mention (lien, #mention ou ID) ; sinon en MP",
    )
    async def add(
        self,
        interaction: discord.Interaction,
        user: str,
        time: str | None = None,
        channel: str | None = None,
    ) -> None:
        bot = bot_of(interaction)
        send_time = check_time(time) if time else bot.cfg.default_send_time
        await interaction.response.defer(ephemeral=True)
        channel_id = (await resolve_channel(bot, channel)).id if channel else None
        uid = store.parse_user_id(user)
        try:
            if uid is None:
                raise ValueError
            member = await bot.fetch_user(uid)
        except (ValueError, discord.NotFound):
            raise app_commands.AppCommandError("utilisateur introuvable.") from None
        store.add_receiver(bot.db, member.id, member.display_name, send_time, channel_id)
        try:
            dest, ping = await bot.destination(member.id)
            await dest.send(
                f"{ping}🎄 Bonjour ! Tu vas recevoir ici chaque jour une case de ton calendrier "
                f"de l'Avent, à {send_time} UTC. Tu peux changer l'heure avec `/mytime`."
            )
            welcome = "message de bienvenue envoyé ✅"
        except discord.HTTPException:
            welcome = (
                "⚠️ impossible de poster dans ce salon"
                if channel_id
                else "⚠️ impossible de lui écrire en MP (MP fermés ou pas de serveur commun)"
            )
        await interaction.followup.send(
            f"**{member.display_name}** ajouté·e ({send_time} UTC, {where(channel_id)}) ; "
            f"{welcome}.",
            ephemeral=True,
        )

    @app_commands.command(description="Retirer un destinataire")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    async def remove(self, interaction: discord.Interaction, receiver: str) -> None:
        store.remove_receiver(bot_of(interaction).db, receiver_id(interaction, receiver))
        await interaction.response.send_message("Destinataire retiré.", ephemeral=True)

    @app_commands.command(description="Lister les destinataires")
    async def list(self, interaction: discord.Interaction) -> None:
        rows = store.receivers(bot_of(interaction).db)
        text = "\n".join(
            f"• **{r['name']}** — {r['send_time']} UTC, {where(r['channel_id'])}" for r in rows
        )
        await interaction.response.send_message(text or "Aucun destinataire.", ephemeral=True)

    @app_commands.command(description="Changer l'heure d'envoi d'un destinataire (UTC)")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    async def time(self, interaction: discord.Interaction, receiver: str, time: str) -> None:
        send_time = check_time(time)
        store.set_send_time(bot_of(interaction).db, receiver_id(interaction, receiver), send_time)
        await interaction.response.send_message(
            f"Heure réglée sur {send_time} UTC.", ephemeral=True
        )

    @app_commands.command(description="Choisir où arrivent les cases : un salon, ou MP si vide")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    @app_commands.describe(channel="Lien, #mention ou ID du salon ; laisser vide pour les MP")
    async def channel(
        self, interaction: discord.Interaction, receiver: str, channel: str | None = None
    ) -> None:
        bot = bot_of(interaction)
        uid = receiver_id(interaction, receiver)
        await interaction.response.defer(ephemeral=True)
        target = await resolve_channel(bot, channel) if channel else None
        if target:
            try:
                row = store.get_receiver(bot.db, uid)
                name = row["name"] if row else uid
                await target.send(f"🎄 Les cases du calendrier de **{name}** arriveront ici.")
            except discord.HTTPException:
                raise app_commands.AppCommandError(
                    "le bot ne peut pas écrire dans ce salon."
                ) from None
        store.set_channel(bot.db, uid, target.id if target else None)
        await interaction.followup.send(
            f"Les cases arriveront {where(target.id if target else None)}.", ephemeral=True
        )


class DayGroup(
    AdminGroup, name="day", description="Gérer le contenu des cases", default_permissions=ADMIN_ONLY
):
    @app_commands.command(description="Définir le contenu d'une case (image, lien, texte)")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    @app_commands.describe(
        image="Image ajoutée à celles de la case",
        text="Texte de la case (ne touche pas aux images)",
        url="Lien de la case (ne touche pas aux images)",
        replace_images="Supprimer d'abord les images existantes de la case (défaut : non)",
    )
    async def set(
        self,
        interaction: discord.Interaction,
        receiver: str,
        day: Day,
        image: discord.Attachment | None = None,
        url: str | None = None,
        text: str | None = None,
        replace_images: bool = False,
    ) -> None:
        bot = bot_of(interaction)
        uid = receiver_id(interaction, receiver)
        if not (image or url or text or replace_images):
            raise app_commands.AppCommandError("donne au moins une image, un lien ou un texte.")
        if url and not url.startswith(("http://", "https://")):
            raise app_commands.AppCommandError("le lien doit commencer par http(s)://")
        if image and not store.is_image(image.content_type, image.filename):
            raise app_commands.AppCommandError("la pièce jointe n'est pas une image.")
        await interaction.response.defer(ephemeral=True)
        if replace_images:
            delete_files(store.clear_images(bot.db, uid, day))
        if image:
            await bot.save_image(image, uid, day)
        store.set_content(bot.db, uid, day, text, url)
        n = len(store.images(bot.db, uid, day))
        await interaction.followup.send(
            f"Case {day} enregistrée ✅ ({n} image{'s' if n > 1 else ''}).", ephemeral=True
        )

    @app_commands.command(description="Prévisualiser une case")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    async def preview(self, interaction: discord.Interaction, receiver: str, day: Day) -> None:
        bot = bot_of(interaction)
        uid = receiver_id(interaction, receiver)
        row = store.get_content(bot.db, uid, day)
        if row is None:
            await interaction.response.send_message(f"Case {day} vide.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await bot.send_content(partial(interaction.followup.send, ephemeral=True), uid, day, row)

    @app_commands.command(description="Vider une case")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    async def clear(self, interaction: discord.Interaction, receiver: str, day: Day) -> None:
        uid = receiver_id(interaction, receiver)
        delete_files(store.clear_content(bot_of(interaction).db, uid, day))
        await interaction.response.send_message(f"Case {day} vidée.", ephemeral=True)

    @app_commands.command(
        name="import", description="Importer les images des fils du salon (un fil par jour)"
    )
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    @app_commands.describe(
        receiver="Destinataire (facultatif s'il n'y en a qu'un)",
        channel="Salon contenant les fils (par défaut IMPORT_CHANNEL_ID)",
    )
    async def import_threads(
        self,
        interaction: discord.Interaction,
        receiver: str | None = None,
        channel: str | None = None,
    ) -> None:
        bot = bot_of(interaction)
        if receiver:
            uid = receiver_id(interaction, receiver)
        else:
            rows = store.receivers(bot.db)
            if len(rows) != 1:
                raise app_commands.AppCommandError("précise le destinataire (`receiver`).")
            uid = rows[0]["user_id"]
        cid = store.parse_channel_id(channel) if channel else bot.cfg.import_channel_id
        if cid is None:
            raise app_commands.AppCommandError("précise le salon (`channel`).")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            source = bot.get_channel(cid) or await bot.fetch_channel(cid)
        except discord.HTTPException:
            raise app_commands.AppCommandError(
                "salon introuvable ou inaccessible au bot."
            ) from None
        if not isinstance(source, discord.TextChannel | discord.ForumChannel):
            raise app_commands.AppCommandError("ce salon ne peut pas contenir de fils.")

        threads = {t.id: t for t in await source.guild.active_threads() if t.parent_id == cid}
        async for t in source.archived_threads(limit=None):
            threads[t.id] = t

        added: dict[int, int] = {}
        unnamed: list[str] = []
        too_big: list[str] = []
        skipped: Counter[str] = Counter()  # what was not imported, for the report
        failed: list[str] = []
        for t in sorted(threads.values(), key=lambda t: t.name):
            if t.id in bot.cfg.import_skip_thread_ids:
                continue
            day = store.day_from_thread_name(t.name)
            if day is None:
                unnamed.append(t.name)
                continue
            added.setdefault(day, 0)
            async for msg in t.history(limit=None, oldest_first=True):
                if bot.user and msg.author.id == bot.user.id:
                    continue
                # Forwarded messages carry their content in snapshots of the original.
                snaps = msg.message_snapshots
                attachments = msg.attachments + [a for s in snaps for a in s.attachments]
                embeds = msg.embeds + [e for s in snaps for e in s.embeds]
                for att in attachments:
                    if not store.is_image(att.content_type, att.filename):
                        skipped[f"fichier {att.content_type or att.filename}"] += 1
                        continue
                    if att.size > MAX_UPLOAD:
                        too_big.append(f"case {day} : {att.filename}")
                    added[day] += await bot.save_image(att, uid, day)
                for embed in embeds:
                    # Images posted as links: Discord shows them as "image" embeds
                    # (picture in the thumbnail) or rich embeds with a main image.
                    if embed.type == "image":
                        url = embed.thumbnail.proxy_url or embed.thumbnail.url or embed.url
                    else:
                        url = embed.image.proxy_url or embed.image.url
                    if not url:
                        skipped[f"aperçu de lien ({embed.type})"] += 1
                        continue
                    try:
                        new, size = await bot.save_image_url(url, uid, day)
                    except (aiohttp.ClientError, TimeoutError) as e:
                        failed.append(f"case {day} : {e}")
                        continue
                    if size > MAX_UPLOAD:
                        too_big.append(f"case {day} : {url.split('?')[0].rsplit('/', 1)[-1]}")
                    added[day] += new

        name = (store.get_receiver(bot.db, uid) or {"name": uid})["name"]
        lines = [f"📥 **Import pour {name}** ({len(threads)} fils lus)"]
        for day in store.DAYS:
            total = len(store.images(bot.db, uid, day))
            if total:
                lines.append(
                    f"• Case {day} : {total} image(s), dont {added.get(day, 0)} nouvelle(s)"
                )
        empty = [str(d) for d in store.DAYS if not store.images(bot.db, uid, d)]
        if empty:
            lines.append(f"🕳️ Cases sans image : {', '.join(empty)}")
        if unnamed:
            lines.append(f"❓ Fils ignorés (pas de numéro de jour) : {', '.join(unnamed)}")
        if too_big:
            lines.append(
                f"⚠️ Images de plus de 9,5 Mo, trop lourdes pour l'envoi : {', '.join(too_big)}"
            )
        if skipped:
            details = ", ".join(f"{n} × {what}" for what, n in skipped.most_common())
            lines.append(f"ℹ️ Non importé (pas une image) : {details}")
        if failed:
            lines.append(f"❌ Téléchargements échoués : {'; '.join(failed)}")
        text = "\n".join(lines)
        await interaction.followup.send(text[:1990], ephemeral=True)

    @app_commands.command(description="Envoyer une case maintenant (test ou renvoi)")
    @app_commands.autocomplete(receiver=receiver_autocomplete)
    async def send(self, interaction: discord.Interaction, receiver: str, day: Day) -> None:
        bot = bot_of(interaction)
        uid = receiver_id(interaction, receiver)
        await interaction.response.defer(ephemeral=True)
        await bot.send_door(uid, day)
        store.mark_sent(bot.db, uid, day, datetime.now(UTC))
        await interaction.followup.send(f"Case {day} envoyée ✅", ephemeral=True)


@app_commands.command(description="Vue d'ensemble : contenus définis et cases ouvertes")
@app_commands.check(is_admin)
@app_commands.default_permissions()
async def status(interaction: discord.Interaction) -> None:
    grid = store.status_grid(bot_of(interaction).db)
    legend = "X = contenu défini · s = envoyée · o = ouverte"
    await interaction.response.send_message(
        f"```\n{grid}\n```\n{legend}" if grid else "Aucun destinataire.", ephemeral=True
    )


@app_commands.command(description="Voir ou changer ton heure de réception (UTC)")
@app_commands.describe(time="Nouvelle heure HH:MM en UTC")
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def mytime(interaction: discord.Interaction, time: str | None = None) -> None:
    bot = bot_of(interaction)
    me = store.get_receiver(bot.db, interaction.user.id)
    if me is None:
        await interaction.response.send_message(
            "Tu ne fais pas partie des destinataires du calendrier.", ephemeral=True
        )
        return
    if time is None:
        await interaction.response.send_message(
            f"Tu reçois ta case chaque jour à {me['send_time']} UTC.", ephemeral=True
        )
        return
    send_time = check_time(time)
    store.set_send_time(bot.db, me["user_id"], send_time)
    await interaction.response.send_message(
        f"C'est noté ! Tu recevras tes cases à {send_time} UTC. "
        "(Si cette heure est déjà passée et que la case du jour n'est pas arrivée, "
        "elle arrive dans la minute.)",
        ephemeral=True,
    )
    await bot.notify(f"🕒 **{me['name']}** a changé son heure de réception : {send_time} UTC.")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cfg = Config.from_env()
    AdventBot(cfg).run(cfg.token, log_handler=None)


if __name__ == "__main__":
    main()
