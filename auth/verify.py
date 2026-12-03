from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from auth.config import Config
from auth.general import build_unknown_error_embed

_PESUAUTH_URL = "https://pesu-auth.onrender.com/authenticate"


def _hash_srn(srn: str) -> str:
    return hashlib.sha256(srn.strip().upper().encode()).hexdigest()


def _year_from_srn(srn: str) -> str | None:
    val = srn.strip().upper()
    year_part = val[6:8]
    if year_part.isdigit():
        return str(2000 + int(year_part))
    return None


def _resolve_branch(data: dict) -> str | None:
    return data.get("profile", {}).get("branchShortCode")


async def _call_pesuauth(username: str, password: str) -> dict | None:
    payload = {
        "username": username,
        "password": password,
        "profile": True,
    }
    try:
        async with httpx.AsyncClient(timeout=60) as http:
            resp = await http.post(_PESUAUTH_URL, json=payload)
            return resp.json()
    except (httpx.HTTPError, httpx.TimeoutException, ValueError):
        return None


async def _authenticate(username: str, password: str) -> dict | None:
    data = await _call_pesuauth(username, password)
    return data


class SlashVerify(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.client: Any = bot
        self.config = Config(bot)

    @app_commands.command(
        name="verify",
        description="Verify yourself using your SRN/PRN and PESU Academy password.",
    )
    @app_commands.describe(
        srn="SRN/PRN (e.g. PESxUGxxXXX or PESx20xxXXX)",
        password="Your PESU Academy portal password",
    )
    async def verify(
        self, interaction: discord.Interaction, srn: str, password: str
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if not self.client.verify_enabled:
            await interaction.followup.send(
                "Verification is currently disabled. Try again later!", ephemeral=True
            )
            return

        if not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "dawgg, what u wanna achieve with this? (you must be a member of the PESU-MC to verify)",
                ephemeral=True,
            )
            return

        member = interaction.user
        srn_hash = _hash_srn(srn)

        banned = await self.client.link_collection.find_one(
            {
                "banned": True,
                "$or": [{"userId": str(member.id)}, {"srnHash": srn_hash}],
            }
        )
        if banned:
            await interaction.followup.send(
                "This account or SRN is banned from verification.", ephemeral=True
            )
            return

        existing = await self.client.link_collection.find_one(
            {"userId": str(member.id), "linkedAt": {"$exists": True}}
        )
        if existing and all(existing.get(key) for key in ("branch", "year", "campus")):
            roles_to_restore: list[discord.Role] = []
            year = existing.get("year", "")
            year_key = year.removeprefix("Batch of ") if isinstance(year, str) else ""
            campus_key = existing.get("campus")
            for category, key in [
                ("YEAR", year_key),
                ("BRANCH", existing.get("branch")),
                ("CAMPUS", campus_key),
            ]:
                if key:
                    try:
                        role = self.config.get_role(category, key)
                        if role not in member.roles:
                            roles_to_restore.append(role)
                    except ValueError:
                        pass
            try:
                verified_role = self.config.verified_role
                if verified_role not in member.roles:
                    roles_to_restore.append(verified_role)
                if roles_to_restore:
                    await member.add_roles(
                        *roles_to_restore,
                        reason="Restored verification roles via /verify",
                    )
            except ValueError:
                pass
            except discord.Forbidden:
                await interaction.followup.send(
                    "Your account is already verified, but I lack permission to restore your roles. Contact an admin!",
                    ephemeral=True,
                )
                return

            if roles_to_restore:
                await interaction.followup.send(
                    "Welcome back homie! Your account was already verified, so I restored your missing roles: "
                    + ", ".join(role.name for role in roles_to_restore),
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "Your account is already verified gng, chillout!",
                    ephemeral=True,
                )
            return

        srn_conflict = await self.client.link_collection.find_one(
            {
                "srnHash": srn_hash,
                "linkedAt": {"$exists": True},
                "userId": {"$ne": str(member.id)},
            }
        )
        if srn_conflict:
            try:
                log = discord.Embed(
                    title="Duplicate SRN attempt",
                    color=discord.Color.red(),
                    timestamp=datetime.now(tz=timezone.utc),
                )
                log.add_field(
                    name="Attempting user", value=f"{member.mention} ({member.id})"
                )
                log.add_field(
                    name="Already linked to",
                    value=f"<@{srn_conflict['userId']}> ({srn_conflict['userId']})",
                )
                await self.config.mod_logs_channel.send(embed=log)
            except Exception:
                pass
            await interaction.followup.send(
                "Big brain move uh? (This SRN is already linked to another account. Contact an admin if this is an error)",
                ephemeral=True,
            )
            return

        data = await _authenticate(srn, password)
        if not data or not data.get("status"):
            msg = (
                data.get("message", "Authentication failed.")
                if data
                else "Could not reach the PESUAuth API."
            )
            await interaction.followup.send(
                f"Verification failed: {msg}", ephemeral=True
            )
            return

        profile = data.get("profile", {})
        srn_val = profile.get("srn")
        prn_val = profile.get("prn")

        def is_real_id(val: Any) -> bool:
            return bool(
                val and str(val).strip().upper() not in ("NA", "N/A", "NONE", "")
            )

        if is_real_id(srn_val):
            verified_srn_or_prn = srn_val.strip().upper()
        elif is_real_id(prn_val):
            verified_srn_or_prn = prn_val.strip().upper()
        else:
            verified_srn_or_prn = srn.strip().upper()

        campus_code = str(profile.get("campusCode", "")).strip()
        campus_api = {"1": "RRC", "2": "ECC"}.get(campus_code)
        year = _year_from_srn(verified_srn_or_prn)

        branch_role_key = _resolve_branch(data)
        if branch_role_key not in self.config.ROLES.get("BRANCH", {}):
            branch_role_key = "OTHER"

        if year:
            grad_year = str(int(year) + 4)
            display_year = f"Batch of {grad_year}"

        display_campus = campus_api or f"Unknown campus code ({campus_code})"

        roles_to_add: list[discord.Role] = []
        skipped: list[str] = []
        for role_type, key, label in [
            ("YEAR", grad_year, f"Year ({display_year})"),
            ("BRANCH", branch_role_key, f"Branch ({branch_role_key})"),
            ("CAMPUS", campus_api, f"Campus ({display_campus})"),
        ]:
            if key:
                try:
                    roles_to_add.append(self.config.get_role(role_type, key))
                except ValueError:
                    skipped.append(label)
            else:
                skipped.append(label)
        try:
            roles_to_add.append(self.config.verified_role)
        except ValueError:
            skipped.append("Verified")

        if roles_to_add:
            try:
                await member.add_roles(*roles_to_add, reason="Verified via /verify")
            except discord.Forbidden:
                await interaction.followup.send(
                    "Verified, but I lack permission to assign roles. Contact an admin!",
                    ephemeral=True,
                )
                return

        now = datetime.now(tz=timezone.utc)
        await self.client.link_collection.update_one(
            {"userId": str(member.id)},
            {
                "$set": {
                    "userId": str(member.id),
                    "srnHash": srn_hash,
                    "branch": branch_role_key,
                    "year": display_year,
                    "campus": display_campus,
                    "linkedAt": now,
                },
                "$setOnInsert": {"banned": False, "joinedAt": now},
            },
            upsert=True,
        )

        try:
            log = discord.Embed(
                title="Member verified", color=discord.Color.green(), timestamp=now
            )
            log.add_field(
                name="User", value=f"{member.mention} ({member.id})", inline=False
            )
            log.add_field(name="Branch", value=branch_role_key, inline=True)
            log.add_field(name="Year", value=display_year, inline=True)
            log.add_field(name="Campus", value=display_campus, inline=True)
            if skipped:
                log.add_field(
                    name="Roles not found", value=", ".join(skipped), inline=False
                )
            await self.config.mod_logs_channel.send(embed=log)
        except Exception:
            pass

        role_names = ", ".join(r.name for r in roles_to_add) if roles_to_add else "none"
        reply = f"Verified. Roles assigned: {role_names}."
        if skipped:
            reply += f"\nNote: some roles are not configured and were skipped: {', '.join(skipped)}."
        await interaction.followup.send(reply, ephemeral=True)

    @verify.error
    async def verify_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        orig = (
            error.original
            if isinstance(error, app_commands.CommandInvokeError)
            else error
        )
        await interaction.followup.send(
            embed=build_unknown_error_embed(orig), ephemeral=True
        )

    @app_commands.command(
        name="ban",
        description="Ban a member and block future verification. Admin only!",
    )
    @app_commands.describe(user="The member to ban", reason="Reason for the ban")
    async def ban(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if not isinstance(interaction.user, discord.Member) or not self.config.is_admin(
            interaction.user
        ):
            await interaction.followup.send(
                "You are not allowed to use this command.", ephemeral=True
            )
            return

        await self.client.link_collection.update_one(
            {"userId": str(user.id)},
            {
                "$set": {
                    "userId": str(user.id),
                    "banned": True,
                    "bannedAt": datetime.now(tz=timezone.utc),
                    "bannedBy": str(interaction.user.id),
                },
                "$setOnInsert": {"joinedAt": datetime.now(tz=timezone.utc)},
            },
            upsert=True,
        )

        try:
            await user.ban(reason=reason or f"Banned by {interaction.user}")
        except discord.Forbidden:
            log = discord.Embed(
                title="Ban failed",
                description="The ban flag was saved, but I lack permission to ban the member.",
                color=discord.Color.red(),
                timestamp=datetime.now(tz=timezone.utc),
            )
            log.add_field(name="User", value=f"{user.mention} ({user.id})")
            log.add_field(name="By", value=interaction.user.mention)
            await self.config.mod_logs_channel.send(embed=log)
            await interaction.followup.send(
                "The ban record was saved, but I lack permission to ban this member.",
                ephemeral=True,
            )
            return

        log = discord.Embed(
            title="Member banned",
            description=reason or "Banned using /ban.",
            color=discord.Color.red(),
            timestamp=datetime.now(tz=timezone.utc),
        )
        log.add_field(name="User", value=f"{user.mention} ({user.id})")
        log.add_field(name="By", value=interaction.user.mention)
        await self.config.mod_logs_channel.send(embed=log)
        await interaction.followup.send(
            f"Banned {user.mention} and blocked their future verification.",
            ephemeral=True,
        )

    @app_commands.command(
        name="unban", description="Unban a user and clear their ban flag. Admin only!"
    )
    @app_commands.describe(
        user_id="The Discord user ID to unban", reason="Reason for the unban"
    )
    async def unban(
        self,
        interaction: discord.Interaction,
        user_id: str,
        reason: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if not isinstance(interaction.user, discord.Member) or not self.config.is_admin(
            interaction.user
        ):
            await interaction.followup.send(
                "You are not allowed to use this command.", ephemeral=True
            )
            return
        if interaction.guild is None:
            await interaction.followup.send(
                "This command can only be used inside the server.", ephemeral=True
            )
            return
        try:
            user = await self.client.fetch_user(int(user_id.strip()))
        except (ValueError, discord.NotFound):
            await interaction.followup.send(
                "Enter a valid Discord user ID.", ephemeral=True
            )
            return

        try:
            await interaction.guild.unban(
                user, reason=reason or f"Unbanned by {interaction.user}"
            )
        except discord.NotFound:
            await self.client.link_collection.update_one(
                {"userId": str(user.id)},
                {
                    "$set": {"banned": False},
                    "$unset": {"bannedAt": "", "bannedBy": ""},
                },
            )
            log = discord.Embed(
                title="Ban flag cleared",
                description="The user was not Discord-banned; their database ban flag was cleared.",
                color=discord.Color.green(),
                timestamp=datetime.now(tz=timezone.utc),
            )
            log.add_field(name="User", value=f"{user} ({user.id})")
            log.add_field(name="By", value=interaction.user.mention)
            await self.config.mod_logs_channel.send(embed=log)
            await interaction.followup.send(
                "The user was not Discord-banned; their saved ban flag was cleared.",
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            await interaction.followup.send(
                "I lack permission to unban this user.", ephemeral=True
            )
            return

        await interaction.followup.send(f"Unbanned {user}.", ephemeral=True)

    @app_commands.command(
        name="deverify", description="Remove a user's verification. Admin only!"
    )
    @app_commands.describe(user="The member to deverify")
    async def deverify(
        self, interaction: discord.Interaction, user: discord.Member
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "This command can only be used inside the server.", ephemeral=True
            )
            return
        if not self.config.is_admin(interaction.user):
            await interaction.followup.send(
                "HAHAHA noob, YOU can't do that!", ephemeral=False
            )
            return

        result = await self.client.link_collection.delete_one({"userId": str(user.id)})
        if result.deleted_count == 0:
            await interaction.followup.send(
                f"{user.mention} was not verified.", ephemeral=True
            )
            return

        verif_role_ids = set()
        for cat_name in ["BRANCH", "YEAR", "CAMPUS"]:
            for role_id in self.config.ROLES.get(cat_name, {}).values():
                verif_role_ids.add(role_id)

        verified_id = self.config.ROLES.get("FUNCTIONAL", {}).get("VERIFIED")
        if verified_id:
            verif_role_ids.add(verified_id)

        roles_to_remove = [r for r in user.roles if r.id in verif_role_ids]

        if roles_to_remove:
            try:
                await user.remove_roles(
                    *roles_to_remove, reason=f"Deverified by {interaction.user}"
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    "Record removed from database, but could not strip roles ..check bot permissions.",
                    ephemeral=True,
                )
                return

        try:
            log = discord.Embed(
                title="Member de-verified",
                color=discord.Color.orange(),
                timestamp=datetime.now(tz=timezone.utc),
            )
            log.add_field(name="User", value=f"{user.mention} ({user.id})")
            log.add_field(name="By", value=f"{interaction.user.mention}")
            await self.config.mod_logs_channel.send(embed=log)
        except Exception:
            pass

        await interaction.followup.send(
            f"De-verified {user.mention} and removed their roles.", ephemeral=True
        )

    @deverify.error
    async def deverify_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        orig = (
            error.original
            if isinstance(error, app_commands.CommandInvokeError)
            else error
        )
        await interaction.followup.send(
            embed=build_unknown_error_embed(orig), ephemeral=True
        )

    @app_commands.command(
        name="info", description="Show verification details for a user. Admin only!"
    )
    @app_commands.describe(user="The member to look up")
    async def info(
        self, interaction: discord.Interaction, user: discord.Member
    ) -> None:
        await interaction.response.defer(ephemeral=False)

        if not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "This command can only be used inside the server.", ephemeral=False
            )
            return
        if not self.config.is_admin(interaction.user):
            await interaction.followup.send(
                "HAHAHA noob, YOU can't do that!", ephemeral=False
            )
            return

        record = await self.client.link_collection.find_one({"userId": str(user.id)})
        if not record:
            await interaction.followup.send(
                f"{user.mention} has not been verified.", ephemeral=False
            )
            return

        embed = discord.Embed(
            title=f"Info: {user.display_name}",
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Branch", value=record.get("branch", "N/A"), inline=True)
        embed.add_field(name="Year", value=record.get("year", "N/A"), inline=True)
        embed.add_field(name="Campus", value=record.get("campus", "N/A"), inline=True)
        linked_at = record.get("linkedAt")
        if linked_at:
            embed.add_field(
                name="Verified at",
                value=f"<t:{int(linked_at.timestamp())}:f>",
                inline=False,
            )

        embed.set_footer(text="Xymic")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @info.error
    async def info_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        orig = (
            error.original
            if isinstance(error, app_commands.CommandInvokeError)
            else error
        )
        await interaction.followup.send(
            embed=build_unknown_error_embed(orig), ephemeral=False
        )

    @app_commands.command(
        name="auth", description="Enable or disable the /verify command. Admin only!"
    )
    @app_commands.describe(state="on to enable, off to disable")
    @app_commands.choices(
        state=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    async def auth(
        self, interaction: discord.Interaction, state: app_commands.Choice[str]
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "This command can only be used inside the server.", ephemeral=True
            )
            return
        if not self.config.is_admin(interaction.user):
            await interaction.followup.send(
                "HAHAHA noob, YOU can't do that!", ephemeral=False
            )
            return

        enabling = state.value == "on"
        if self.client.verify_enabled == enabling:
            status = "already enabled" if enabling else "already disabled"
            await interaction.followup.send(
                f"Verification is {status}.", ephemeral=True
            )
            return

        self.client.verify_enabled = enabling
        status = "enabled" if enabling else "disabled"

        try:
            log = discord.Embed(
                title=f"Verification {status}",
                color=discord.Color.green() if enabling else discord.Color.red(),
                timestamp=datetime.now(tz=timezone.utc),
            )
            log.add_field(
                name="Changed by",
                value=f"{interaction.user.mention} ({interaction.user.id})",
            )
            await self.config.mod_logs_channel.send(embed=log)
        except Exception:
            pass

        await interaction.followup.send(
            f"Verification has been {status}.", ephemeral=True
        )

    @auth.error
    async def auth_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        orig = (
            error.original
            if isinstance(error, app_commands.CommandInvokeError)
            else error
        )
        await interaction.followup.send(
            embed=build_unknown_error_embed(orig), ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SlashVerify(bot))
