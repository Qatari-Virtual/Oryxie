"""Discord presentation cog for publishing Christmas Operations 2026 Wrapped cards & PDFs."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from services.christmas_wrapped_service import (
    BANNER_PATH,
    DEFAULT_CACHE_DIR,
    ChristmasWrappedService,
    SHOP_HOURS_FLIGHT_NUM,
    WrappedRendererError,
)

logger = logging.getLogger(__name__)

MAX_DISCORD_UPLOAD_BYTES = 24 * 1024 * 1024  # Safe buffer under 25 MB default server limit


class ChristmasWrappedCog(commands.Cog, name="ChristmasWrapped"):
    """Builds all Christmas Ops 2026 Wrapped cards/PDFs in cache, then posts in seconds."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._publish_lock = asyncio.Lock()

    def _get_service(self) -> ChristmasWrappedService:
        svc = getattr(self.bot, "christmas_wrapped_service", None)
        if svc is None:
            svc = ChristmasWrappedService(self.bot)
            self.bot.christmas_wrapped_service = svc
        return svc

    def _log_diagnostics(self, context: str, svc: ChristmasWrappedService) -> dict:
        diag = svc.diagnose_environment(DEFAULT_CACHE_DIR)
        logger.info(
            "[XMAS-WRAPPED][DIAG:%s] platform=%s python=%s browser=%r version=%r cache_dir=%s writable=%s missing_assets=%s",
            context,
            diag["platform"],
            diag["python"],
            diag["browser_path"],
            diag["browser_version"],
            diag["cache_dir"],
            diag["cache_writable"],
            diag["missing_assets"],
        )
        if not diag["browser_path"]:
            logger.warning(
                "[XMAS-WRAPPED][DIAG:%s] ⚠️ NO Chrome/Chromium/Edge detected! "
                "PDF/PNG rendering will fail on this host until installed "
                "(e.g. Ubuntu/Debian: `sudo apt-get update && sudo apt-get install -y chromium` or `chromium-browser`).",
                context,
            )
        if not diag["cache_writable"]:
            logger.warning(
                "[XMAS-WRAPPED][DIAG:%s] ⚠️ Cache dir not writable: %s",
                context,
                diag["cache_error"],
            )
        return diag

    async def cog_load(self) -> None:
        logger.info("[XMAS-WRAPPED] Cog loaded successfully; running environment diagnostics...")
        try:
            self._log_diagnostics("STARTUP", self._get_service())
        except Exception:
            logger.exception("[XMAS-WRAPPED] Startup diagnostics failed unexpectedly.")

    @app_commands.command(
        name="send_christmas_wrapped",
        description="Build all Christmas Ops 2026 Wrapped PDFs/PNGs in cache, then showcase in a thread.",
    )
    @app_commands.describe(
        pilot_callsign="Optional callsign (e.g. QRV016) to test-send only ONE pilot.",
        include_yearbook="Attach the combined VA Yearbook PDF to the hero message (default: True).",
        ping_pilots="Ping each pilot inside the thread (set False for quiet dev testing).",
        rebuild_cache="Force re-rendering even if cached PDFs/PNGs already exist (default: False).",
        workers="Parallel render workers (1–4; default: 2, VPS can use 3–4).",
        delay_seconds="Pause between each pilot post to avoid rate limits (0.4–10s, default: 0.8).",
        thread_name="Custom title for the showcase thread.",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def send_christmas_wrapped(
        self,
        interaction: discord.Interaction,
        pilot_callsign: Optional[str] = None,
        include_yearbook: bool = True,
        ping_pilots: bool = True,
        rebuild_cache: bool = False,
        workers: int = 2,
        delay_seconds: float = 0.8,
        thread_name: Optional[str] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        if self._publish_lock.locked():
            return await interaction.followup.send(
                "⏳ A Christmas Wrapped run is already in progress. Please wait for it to finish.",
                ephemeral=True,
            )

        target_channel = interaction.channel
        if not isinstance(target_channel, discord.TextChannel):
            return await interaction.followup.send(
                "❌ Run this command inside a standard text channel where threads can be created.",
                ephemeral=True,
            )

        delay = max(0.4, min(10.0, float(delay_seconds)))
        safe_workers = max(1, min(4, int(workers)))
        svc = self._get_service()

        logger.info(
            "[XMAS-WRAPPED] /send_christmas_wrapped invoked by %s (%s) in guild=%s channel=#%s (%s) "
            "| pilot_callsign=%r include_yearbook=%s ping_pilots=%s rebuild_cache=%s workers=%s delay=%s",
            interaction.user,
            interaction.user.id,
            interaction.guild_id,
            target_channel.name,
            target_channel.id,
            pilot_callsign,
            include_yearbook,
            ping_pilots,
            rebuild_cache,
            safe_workers,
            delay,
        )
        diag = self._log_diagnostics("RUN", svc)
        if not diag["browser_path"]:
            return await interaction.followup.send(
                "❌ **No headless Chrome / Chromium / Edge found on this host.**\n"
                "Check PM2 logs (`[XMAS-WRAPPED][DIAG:RUN]`). On Ubuntu/Debian VPS, install with:\n"
                "`sudo apt-get update && sudo apt-get install -y chromium`",
                ephemeral=True,
            )

        async with self._publish_lock:
            t_start = time.monotonic()
            logger.info("[XMAS-WRAPPED] Loading DB bundle for Christmas Ops 2026...")
            try:
                bundle = await svc.build_wrapped_bundle(
                    flight_num_for_shop_hours=SHOP_HOURS_FLIGHT_NUM,
                    exclude_test_hours=True,
                )
            except Exception as exc:
                logger.exception("[XMAS-WRAPPED] Failed building Christmas Wrapped data bundle.")
                return await interaction.followup.send(
                    f"❌ Could not load Christmas Wrapped data: `{exc}`",
                    ephemeral=True,
                )

            all_pilots = bundle["pilots"]
            va = bundle["va_summary"]
            logger.info(
                "[XMAS-WRAPPED] Bundle loaded in %.2fs | pilots=%s arrived_legs=%s dispatches=%s total_nm=%s bonus_hrs=%s",
                time.monotonic() - t_start,
                va["total_pilots"],
                va["total_arrived_legs"],
                va["total_dispatches"],
                va["total_nm"],
                va["total_bonus_hours"],
            )
            if not all_pilots:
                return await interaction.followup.send(
                    "⚠️ No pilots with ARRIVED Christmas 2026 dispatches were found.",
                    ephemeral=True,
                )

            if pilot_callsign:
                needle = pilot_callsign.strip().upper()
                selected_pilots = [p for p in all_pilots if p["callsign"].upper() == needle]
                if not selected_pilots:
                    return await interaction.followup.send(
                        f"❌ Pilot `{needle}` was not found among the {len(all_pilots)} pilots with arrived dispatches.",
                        ephemeral=True,
                    )
                send_yearbook = False
            else:
                selected_pilots = all_pilots
                send_yearbook = include_yearbook

            total_count = len(selected_pilots)
            status_msg = await interaction.followup.send(
                f"🛠️ Building Wrapped cache: **0/{total_count}** done… (`{safe_workers}` workers)",
                ephemeral=True,
                wait=True,
            )

            # Thread-safe live progress updater (throttled so Discord edits stay clean).
            loop = asyncio.get_running_loop()
            progress_state = {"done": 0, "last_cs": "", "cached": 0, "last_edit": 0.0}

            async def _edit_status(text: str) -> None:
                try:
                    await status_msg.edit(content=text)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

            def on_progress(done: int, total: int, cs: str, from_cache: bool) -> None:
                progress_state["done"] = done
                progress_state["last_cs"] = cs
                if from_cache:
                    progress_state["cached"] += 1
                now = time.monotonic()
                should_edit = (done == 1) or (done == total) or (now - progress_state["last_edit"] >= 1.8)
                if should_edit:
                    progress_state["last_edit"] = now
                    tag = " *(cached)*" if from_cache else ""
                    bar_len = 12
                    filled = int((done / max(1, total)) * bar_len)
                    bar = "█" * filled + "░" * (bar_len - filled)
                    msg = (
                        f"🛠️ Building Wrapped cache: **{done}/{total}** done `{bar}`\n"
                        f"Latest: `{cs}`{tag} • Elapsed: **{now - t_start:.1f}s**"
                    )
                    logger.info("[ChristmasWrapped] Cache progress %s/%s (%s%s)", done, total, cs, tag)
                    asyncio.run_coroutine_threadsafe(_edit_status(msg), loop)

            # Phase 1: Render missing (or rebuilt) assets in parallel into persistent cache.
            t_render = time.monotonic()
            cached_assets, render_errors = await svc.render_batch(
                selected_pilots,
                va,
                cache_dir=DEFAULT_CACHE_DIR,
                force=rebuild_cache,
                max_workers=safe_workers,
                on_progress=on_progress,
            )

            yearbook_path = None
            yearbook_note = ""
            if send_yearbook:
                await _edit_status(
                    f"📚 **{total_count}/{total_count}** pilots cached! Building Master Yearbook PDF…"
                )
                try:
                    yb_path = await svc.render_yearbook_pdf(
                        bundle, DEFAULT_CACHE_DIR, force=rebuild_cache
                    )
                    yb_size = yb_path.stat().st_size
                    if yb_size <= MAX_DISCORD_UPLOAD_BYTES:
                        yearbook_path = yb_path
                        yearbook_note = f"\n📚 Master Yearbook PDF attached ({yb_size / (1024 * 1024):.1f} MB)."
                    else:
                        yearbook_note = (
                            f"\n⚠️ Master Yearbook PDF skipped ({yb_size / (1024 * 1024):.1f} MB exceeds Discord's 24 MB cap)."
                        )
                except WrappedRendererError as exc:
                    logger.exception("Yearbook PDF generation failed.")
                    yearbook_note = f"\n⚠️ Yearbook PDF failed: `{exc}`"

            render_secs = time.monotonic() - t_render
            await _edit_status(
                f"🚀 All **{len(cached_assets)}/{total_count}** ready in **{render_secs:.1f}s**! "
                f"Publishing to {target_channel.mention} now…"
            )

            # Phase 2: Blast everything to Discord back-to-back from cache!
            t_post = time.monotonic()
            embed = discord.Embed(
                title="🎄✨ Qatari Virtual — Christmas Operations 2026 Wrapped",
                description=(
                    "Thank you to every pilot and co-pilot who flew festive dispatches out of **Doha (OTHH)**! "
                    "Open the thread below to browse every pilot's **Wrapped card & full keepsake PDF** — "
                    "including flights, route map, Ticket → Cookie conversions, and shop rewards.\n\n"
                    "React, cheer each other on, and download your copy! 🎁"
                ),
                color=0x8A1538,
            )
            embed.add_field(name="Pilots Flown", value=f"**{va['total_pilots']}**", inline=True)
            embed.add_field(name="Arrived Legs", value=f"**{va['total_arrived_legs']:,}**", inline=True)
            embed.add_field(name="Total Distance", value=f"**{va['total_nm']:,} NM**", inline=True)
            embed.add_field(name="PAX Goal Smashed", value="**28,000** *(5K→7K→20K→28K!)*", inline=True)
            embed.add_field(name="Event Dates", value=f"**{va['event_window']}**", inline=True)
            embed.add_field(name="Shop Bonus Hours", value=f"**+{va['total_bonus_hours']} hrs**", inline=True)

            top_lines = [
                f"**#{i}** `{p['callsign']}` — {p['name']} ({p['total_legs']} legs • {p['tickets_total']:,} tickets)"
                for i, p in enumerate(va["top_pilots_by_legs"][:3], start=1)
            ]
            if top_lines:
                embed.add_field(name="🏆 Top Christmas Aviators", value="\n".join(top_lines), inline=False)

            embed.set_footer(text="Qatari Virtual • Christmas Operations 2026 • Official Event Recap")
            embed.timestamp = discord.utils.utcnow()

            hero_files: list[discord.File] = []
            if BANNER_PATH.is_file():
                hero_files.append(discord.File(str(BANNER_PATH), filename="christmas_banner.webp"))
                embed.set_image(url="attachment://christmas_banner.webp")
            if yearbook_path is not None:
                hero_files.append(discord.File(str(yearbook_path), filename=yearbook_path.name))

            try:
                hero_msg = await target_channel.send(embed=embed, files=hero_files)
                logger.info(
                    "[XMAS-WRAPPED] Hero message posted msg_id=%s channel=%s yearbook_attached=%s",
                    hero_msg.id,
                    target_channel.id,
                    yearbook_path is not None,
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.exception("[XMAS-WRAPPED] Failed sending Christmas Wrapped hero message.")
                return await _edit_status(
                    f"❌ Failed to post hero message in {target_channel.mention}: `{exc}`"
                )

            final_thread_name = (thread_name or "🎄 Christmas Ops 2026 — Pilot Wrapped")[:100]
            try:
                thread = await hero_msg.create_thread(name=final_thread_name, auto_archive_duration=10080)
                logger.info("[XMAS-WRAPPED] Thread created thread_id=%s name=%r", thread.id, final_thread_name)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.exception("[XMAS-WRAPPED] Failed creating Christmas Wrapped thread.")
                return await _edit_status(
                    f"⚠️ Hero message posted, but failed to create thread: `{exc}`"
                )

            posted = 0
            failed = list(render_errors)
            allowed = discord.AllowedMentions(users=True) if ping_pilots else discord.AllowedMentions.none()

            for pilot in selected_pilots:
                cs = pilot["callsign"]
                paths = cached_assets.get(cs)
                if not paths:
                    continue
                pdf_path, png_path = paths
                try:
                    mention = (
                        f"<@{pilot['discordid']}>"
                        if (ping_pilots and pilot.get("discordid"))
                        else f"**{pilot['name']}**"
                    )
                    hours_piece = ""
                    if pilot["bonus_hours"] > 0:
                        if pilot["filed_pirep_ids"]:
                            pids = ", ".join(f"#{x}" for x in pilot["filed_pirep_ids"])
                            hours_piece = f" • **+{pilot['bonus_hours']} bonus hrs** (PIREP {pids})"
                        else:
                            hours_piece = f" • **+{pilot['bonus_hours']} bonus hrs** *(pending)*"
                    elif pilot.get("has_excluded_hour_test"):
                        hours_piece = " • *(staff test hrs excluded)*"

                    content = (
                        f"🎄 **{mention}** (`{cs}`) — "
                        f"**{pilot['total_legs']} legs** • **{pilot['dest_count']} destinations** • "
                        f"**{pilot['tickets_total']:,} tickets**{hours_piece}"
                    )
                    await thread.send(
                        content=content,
                        files=[
                            discord.File(str(png_path), filename=png_path.name),
                            discord.File(str(pdf_path), filename=pdf_path.name),
                        ],
                        allowed_mentions=allowed,
                    )
                    posted += 1
                    logger.info(
                        "[XMAS-WRAPPED] Posted %s/%s -> %s (png=%.2fMB pdf=%.2fMB)",
                        posted,
                        total_count,
                        cs,
                        png_path.stat().st_size / (1024 * 1024),
                        pdf_path.stat().st_size / (1024 * 1024),
                    )
                except Exception as exc:
                    logger.exception("[XMAS-WRAPPED] Failed publishing wrapped for pilot %s", cs)
                    failed.append(f"{cs}: {exc}")

                if len(selected_pilots) > 1:
                    await asyncio.sleep(delay)

            post_secs = time.monotonic() - t_post
            total_secs = time.monotonic() - t_start
            logger.info(
                "[XMAS-WRAPPED] COMPLETE posted=%s/%s failed=%s cache=%.1fs publish=%.1fs total=%.1fs",
                posted,
                total_count,
                len(failed),
                render_secs,
                post_secs,
                total_secs,
            )

            summary_lines = [
                f"✅ **Christmas Wrapped Showcase Complete!**",
                f"Channel: {target_channel.mention} • Thread: {thread.mention}",
                f"Published: **{posted}/{total_count}** pilot(s){yearbook_note}",
                f"Timing: cache **{render_secs:.1f}s** • publish **{post_secs:.1f}s** • total **{total_secs:.1f}s**",
            ]
            if failed:
                summary_lines.append("⚠️ Failed:\n" + "\n".join(f"- `{item}`" for item in failed[:15]))
            await _edit_status("\n".join(summary_lines))

    @send_christmas_wrapped.error
    async def on_wrapped_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        msg = (
            "❌ Administrator permission is required to use this command."
            if isinstance(error, app_commands.MissingPermissions)
            else f"❌ Error: {error}"
        )
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ChristmasWrappedCog(bot))
