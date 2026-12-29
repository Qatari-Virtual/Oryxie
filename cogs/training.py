# cogs/Training_V2.py created by Ayush 

import discord
from discord.ext import commands
from discord import app_commands
from discord.ui import View, Button, Modal, TextInput
import asyncio
import datetime
import json
import os
from pathlib import Path
import random
import re

# --- CONFIGURATION ---
TRAINING_CHANNEL_ID = int(os.getenv("TRAINING_CHANNEL_ID"))
RECRUITER_ROLE_ID = int(os.getenv("RECRUITER_ROLE_ID"))
WRITTEN_TEST_ROLE_ID = int(os.getenv("WRITTEN_TEST_ROLE_ID"))
CHRO_ROLE_ID = int(os.getenv("CHRO_ROLE_ID"))
IFATC_ROLE_ID = int(os.getenv("IFATC_ROLE_ID"))
BRAND_LOGO_URL = "https://cdn.discordapp.com/attachments/1214282648009056317/1214283143037845534/IMG_7370.PNG?ex=6899920d&is=6898408d&hm=78467d8776c850ac0181a7a8d1ec02613d1bdbc0a1f4a3e612b8bd7edd073424&"  # replace with real logo URL
BRAND_COLOR_RGB = (100, 0, 49)  # maroon #640031

BASE_DIR = Path(__file__).resolve().parent.parent
QUESTIONS_PATH = BASE_DIR / "assets" / "written_test_questions.json"
HISTORY_PATH = BASE_DIR / "data" / "written_test_history.json"
TEST_QUESTION_COUNT = 20
QUESTIONS_PER_CATEGORY = 10  # 10 aircraft + 10 unicom_atc = 20 per test
PASS_SCORE = 16


def _load_questions() -> list[dict]:
    with open(QUESTIONS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


ALL_QUESTIONS = _load_questions()


def _load_history() -> dict:
    if not HISTORY_PATH.exists():
        return {}
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_history(history: dict) -> None:
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=2)
    except Exception as exc:
        print(f"Warning: could not persist written test history: {exc}")


def _pick_category_questions(pool: list[dict], seen_ids: set[str], last_ids: set[str], count: int) -> list[dict]:
    """Pick `count` questions prioritizing unseen IDs, then non-recent IDs on wrap-around."""
    unseen = [q for q in pool if q["id"] not in seen_ids]
    if len(unseen) >= count:
        return random.sample(unseen, k=count)

    # Fewer than `count` unseen left: take all remaining unseen first, then refill from non-last_ids
    chosen = list(unseen)
    chosen_ids = {q["id"] for q in chosen}
    need = count - len(chosen)

    non_recent = [q for q in pool if q["id"] not in last_ids and q["id"] not in chosen_ids]
    if len(non_recent) >= need:
        chosen.extend(random.sample(non_recent, k=need))
        return chosen

    chosen.extend(non_recent)
    chosen_ids.update(q["id"] for q in non_recent)
    remaining = [q for q in pool if q["id"] not in chosen_ids]
    chosen.extend(random.sample(remaining, k=min(count - len(chosen), len(remaining))))
    return chosen


def select_questions_for_user(user_id: int) -> list[dict]:
    """
    Pick 20 balanced questions (10 aircraft + 10 UNICOM/ATC) across Sets A, B, and C
    without repeating previously seen questions until the 60-question bank is exhausted.
    """
    history = _load_history()
    uid = str(user_id)
    entry = history.get(uid, {})
    seen_ids = set(entry.get("seen_ids", []))
    last_ids = set(entry.get("last_ids", []))

    aircraft_pool = [q for q in ALL_QUESTIONS if q.get("category") == "aircraft"]
    unicom_pool = [q for q in ALL_QUESTIONS if q.get("category") == "unicom_atc"]

    # If either pool has fewer than 10 unseen left, start a fresh cycle excluding last_ids
    aircraft_unseen_count = sum(1 for q in aircraft_pool if q["id"] not in seen_ids)
    unicom_unseen_count = sum(1 for q in unicom_pool if q["id"] not in seen_ids)
    if aircraft_unseen_count < QUESTIONS_PER_CATEGORY or unicom_unseen_count < QUESTIONS_PER_CATEGORY:
        seen_ids = set(last_ids)

    picked = (
        _pick_category_questions(aircraft_pool, seen_ids, last_ids, QUESTIONS_PER_CATEGORY)
        + _pick_category_questions(unicom_pool, seen_ids, last_ids, QUESTIONS_PER_CATEGORY)
    )
    random.shuffle(picked)

    new_ids = [q["id"] for q in picked]
    updated_seen = list(seen_ids.union(new_ids))
    history[uid] = {
        "seen_ids": updated_seen,
        "last_ids": new_ids,
    }
    _save_history(history)
    return picked

# --- SELF-CONTAINED UI CLASSES ---

async def resolve_trainee(interaction: discord.Interaction) -> discord.Member:
    """Helper to dynamically resolve the trainee from the thread context."""
    if isinstance(interaction.channel, discord.Thread):
        thread = interaction.channel
        try:
            # The starter message of a thread has the same ID as the thread
            starter_message = await thread.parent.fetch_message(thread.id)
            match = re.search(r"<@!?(\d+)>", starter_message.content)
            if match:
                trainee_id = int(match.group(1))
                return interaction.guild.get_member(trainee_id) or await interaction.guild.fetch_member(trainee_id)
        except Exception as e:
            print(f"Error fetching starter message: {e}")
            
        # Fallback to parsing display name from thread title: "Training for display_name"
        match = re.match(r"Training for (.+)", thread.name)
        if match:
            display_name = match.group(1).strip()
            for m in interaction.guild.members:
                if m.display_name == display_name or m.name == display_name:
                    return m
    return None

class QuestionView(View):
    def __init__(self, author_id: int, timeout: int, options: dict):
        super().__init__(timeout=float(timeout))
        self.author_id = author_id; self.value = None; self.interaction = None
        for label in options.keys(): self.add_item(Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"answer_{label}"))
        self.add_item(Button(label="Skip to Results", style=discord.ButtonStyle.danger, custom_id="chro_skip_test"))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = interaction.data.get("custom_id", "")
        if custom_id == "chro_skip_test":
            chro_role = interaction.guild.get_role(CHRO_ROLE_ID)
            if chro_role and chro_role in interaction.user.roles:
                self.value = "skipped"; self.interaction = interaction; self.stop(); return True
            else:
                await interaction.response.send_message("You do not have permission to use this button.", ephemeral=True); return False
        elif custom_id.startswith("answer_"):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("This is not your test.", ephemeral=True); return False
            self.value = custom_id.split("_")[1]; self.interaction = interaction
            for item in self.children: item.disabled = True
            await interaction.response.edit_message(view=self); self.stop(); return True
        return False

class VerificationModal(Modal, title="Infinite Flight Verification"):
    ifc_username = TextInput(label="IFC Username", required=True)
    def __init__(self, cog: "TrainingCogV2"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        username = self.ifc_username.value
        data = await self.cog.bot.if_api_manager.get_user_stats(discourse_names=[username])
        if data and data.get("errorCode") == 0 and data.get("result"):
            user_info = data["result"][0]
            # IFATC flow: assign IFATC role and skip test
            if user_info.get("atcRank", 0) > 1:
                # assign IFATC role if available
                ifatc_role = interaction.guild.get_role(IFATC_ROLE_ID)
                try:
                    if ifatc_role and ifatc_role not in interaction.user.roles:
                        await interaction.user.add_roles(ifatc_role)
                except Exception:
                    # fail silently if role assignment doesn't work (permissions)
                    pass
                # send the IFATC-specific welcome message
                msg = (
                    f"Welcome, {interaction.user.mention}! Your IFATC status has been confirmed and the IFATC role has been assigned to you. "
                    "You do not need to enter the Qatari Virtual Cadet Training Program. "
                    "To get started, please Provide **5 Callsigns** in priority order between ** 101-499 ** and ping @recruiter."
                )
                await interaction.followup.send(msg)
                return
            # Non-IFATC: send briefing embed
            color = discord.Color.from_rgb(*BRAND_COLOR_RGB)
            embed = discord.Embed(
                title="Pilot Entry Test Briefing",
                description=(
                    "Welcome to Qatari Virtual. Before you begin the written test, please study the following resources carefully."
                ),
                color=color
            )
            embed.add_field(
                name="Required Reading",
                value=( "• [Qatari Virtual Pilot Guidelines](https://drive.google.com/file/d/1FoyWliMfZ6AromV3qoqxbmy2RN_YU-WL/view?usp=share_link)\n"
                        "• [A320 Family Aircraft Guide](https://drive.google.com/file/d/1W3ROBvPRvBHwS6zGETGKjUidtvqf7QPY/view?usp=sharing)\n"
                        "• [Infinite Flight Flying Guide](https://infiniteflight.com/guide/flying-guide)"
                                ),
                 inline=False
)
            embed.add_field(
                name="📖 TEST RULES:",
                value=( "• 20 multiple choice questions\n"
                        "• Each question has a time limit\n"
                        "• You need 16/20 (80%) to pass\n"
                        "• Questions cover aviation knowledge\n"
                        "• No external help allowed\n"
                        "• You can retake if you fail (with recruiter approval)"
                                ),
                 inline=False
)
            embed.add_field(
                name="Questions?",
                value="If you have any questions about the test or the materials, please ping a recruiter.",
                inline=False
            )
            # attach start button view
            await interaction.followup.send(
                f"Hello {interaction.user.mention}. Your account has been verified. Your next step is the written test.",
                embed=embed,
                view=StartTestView(cog=self.cog, author_id=interaction.user.id)
            )
        else:
            await interaction.followup.send("Could not find a user with that IFC username.")

class InitialVerificationView(View):
    def __init__(self, cog: "TrainingCogV2"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Verify Account", style=discord.ButtonStyle.green, custom_id="v2_final_verify")
    async def verify_button(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_modal(VerificationModal(cog=self.cog))

class StartTestView(View):
    def __init__(self, cog: "TrainingCogV2", author_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.author_id = author_id

    @discord.ui.button(label="Start Written Test", style=discord.ButtonStyle.primary, custom_id="v2_final_start_test")
    async def start_button(self, interaction: discord.Interaction, button: Button):
        await self.cog.handle_start_test(interaction)
    
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        author_id = self.author_id
        if author_id == 0:
            trainee = await resolve_trainee(interaction)
            if trainee:
                author_id = trainee.id
        if interaction.user.id != author_id:
            await interaction.response.send_message("This is not your test button.", ephemeral=True)
            return False
        return True

class AuthorizeRetestView(View):
    def __init__(self, cog: "TrainingCogV2", trainee_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.trainee_id = trainee_id
    
    @discord.ui.button(label="Authorize Retest", style=discord.ButtonStyle.secondary, custom_id="v2_final_auth_retest")
    async def authorize_button(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer()
        recruiter_role = interaction.guild.get_role(RECRUITER_ROLE_ID)
        if not recruiter_role or recruiter_role not in interaction.user.roles:
            await interaction.followup.send("Only recruiters can authorize a retest.", ephemeral=True)
            return
        
        trainee_id = self.trainee_id
        if trainee_id == 0:
            trainee = await resolve_trainee(interaction)
        else:
            trainee = interaction.guild.get_member(trainee_id) or await interaction.guild.fetch_member(trainee_id)

        if not trainee:
            await interaction.followup.send("Could not find the original trainee.", ephemeral=True)
            return
        
        # Edit the original message to indicate authorization
        await interaction.edit_original_response(content=f"Retest authorized by {interaction.user.mention}.", view=None)

        # Create persistent TakeRetestView and register it so it stays active while bot runs
        retest_view = TakeRetestView(cog=self.cog, author_id=trainee.id)
        try:
            # register the view so the button callback is available
            self.cog.bot.add_view(retest_view)
        except Exception:
            pass

        # Inform the trainee with recruiter mention and a clear instruction
        await interaction.followup.send(
            content=f"{trainee.mention}, you have been authorized for a retest by {interaction.user.mention}. You may begin whenever you are ready. Click the button below to start.",
            view=retest_view
        )
    
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        recruiter_role = interaction.guild.get_role(RECRUITER_ROLE_ID)
        if recruiter_role and recruiter_role in interaction.user.roles:
            return True
        await interaction.response.send_message("Only recruiters can authorize a retest.", ephemeral=True)
        return False

class TakeRetestView(View):
    def __init__(self, cog: "TrainingCogV2", author_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.author_id = author_id

    @discord.ui.button(label="Take Retest", style=discord.ButtonStyle.success, custom_id="v2_final_take_retest")
    async def retest_button(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer()
        button.disabled = True
        await interaction.edit_original_response(view=self)
        asyncio.create_task(self.cog.run_test_session(interaction))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        author_id = self.author_id
        if author_id == 0:
            trainee = await resolve_trainee(interaction)
            if trainee:
                author_id = trainee.id
        if interaction.user.id != author_id:
            await interaction.response.send_message("This is not your retest button.", ephemeral=True)
            return False
        return True

# --- THE MAIN COG ---
class TrainingCogV2(commands.Cog, name="Training V2"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.active_tests = {}
        # Register persistent views that must be available while bot runs
        self.bot.add_view(InitialVerificationView(self))
        self.bot.add_view(StartTestView(self, author_id=0))
        self.bot.add_view(AuthorizeRetestView(self, trainee_id=0))
        self.bot.add_view(TakeRetestView(self, author_id=0))

    @app_commands.command(name="forcetest", description="Manually start the training flow for a user.")
    async def forcetest(self, interaction: discord.Interaction, user: discord.Member):
        recruiter_role = interaction.guild.get_role(RECRUITER_ROLE_ID)
        has_recruiter_role = recruiter_role and recruiter_role in interaction.user.roles
        has_admin_perms = interaction.user.guild_permissions.administrator
        
        if not (has_recruiter_role or has_admin_perms):
            await interaction.response.send_message("Only recruiters or administrators can use this command.", ephemeral=True)
            return
        await interaction.response.send_message(f"Forcing training flow for {user.mention}...", ephemeral=True)
        await self.start_training_flow(user)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        # Only run training for the specific server
        if member.guild.id == 1073981884075352105:
            # Add the role to new members
            role = member.guild.get_role(1137998383630524477)
            if role:
                try:
                    await member.add_roles(role)
                except Exception:
                    pass  # Fail silently if role assignment doesn't work
            await self.start_training_flow(member)

    async def start_training_flow(self, member: discord.Member):
        training_channel = self.bot.get_channel(TRAINING_CHANNEL_ID)
        if not training_channel: return

        # New multi-line initial message with status and trainer mention
        recruiter_role = training_channel.guild.get_role(RECRUITER_ROLE_ID) if training_channel.guild else None
        trainer_mention = recruiter_role.mention if recruiter_role else "@Recruiter"
        initial_text = (
            f"✈️ Initial Training for {member.mention}\n"
            f"Status: In progress\n"
            f"Trainer: {trainer_mention}"
        )
        initial_message = await training_channel.send(initial_text)
        thread = await initial_message.create_thread(name=f"Training for {member.display_name}")
        color = discord.Color.from_rgb(*BRAND_COLOR_RGB)
        embed = discord.Embed(
            title="Welcome to the Qatari Virtual Discord Server!",
            description="Please click below to verify your account.",
            color=color
        )
        if BRAND_LOGO_URL:
            embed.set_thumbnail(url=BRAND_LOGO_URL)
        await thread.send(embed=embed, view=InitialVerificationView(self))

    async def handle_start_test(self, interaction: discord.Interaction):
        user = interaction.user
        if user.id in self.active_tests:
            await interaction.response.send_message("You already have a test in progress!", ephemeral=True)
            return
        
        await interaction.response.defer()
        
        # disable the start button on the original message
        try:
            view = View.from_message(interaction.message)
            button = discord.utils.get(view.children, custom_id=interaction.data.get("custom_id", ""))
            if button:
                button.disabled = True
                await interaction.edit_original_response(view=view)
        except Exception:
            pass
        
        asyncio.create_task(self.run_test_session(interaction))

    async def run_test_session(self, interaction: discord.Interaction):
        user = interaction.user; channel = interaction.channel
        try:
            questions = select_questions_for_user(user.id)
            self.active_tests[user.id] = {
                "score": 0,
                "total_questions": len(questions),
                "wrong_answers": [],
                "messages": [],
            }
            written_test_role = interaction.guild.get_role(WRITTEN_TEST_ROLE_ID)
            if written_test_role and written_test_role not in user.roles:
                await user.add_roles(written_test_role)
            start_msg = await interaction.followup.send(f"The test for {user.mention} is starting!", ephemeral=False)
            self.active_tests[user.id]["messages"].append(start_msg)
            for i, q_data in enumerate(questions):
                if user.id not in self.active_tests: break
                if q_data.get("image"):
                    img_msg = await channel.send(q_data["image"]); self.active_tests[user.id]["messages"].append(img_msg)
                options_text = "\n".join([f"**{lbl}:** {txt}" for lbl, txt in q_data["options"].items()])
                end_time = discord.utils.utcnow() + datetime.timedelta(seconds=q_data["timeout"])
                embed = discord.Embed(title=f"Question {i + 1}/{len(questions)}", description=f"{q_data['text']}\n\n{options_text}", color=discord.Color.blue())
                msg_content = f"Question closes {discord.utils.format_dt(end_time, style='R')}"
                q_view = QuestionView(user.id, q_data["timeout"], q_data["options"])
                q_msg = await channel.send(content=msg_content, embed=embed, view=q_view)
                self.active_tests[user.id]["messages"].append(q_msg)
                await q_view.wait()
                if q_view.value == "skipped":
                    await q_view.interaction.response.send_message("Test has been ended by a staff member.", ephemeral=True)
                    for j, rem_q in enumerate(questions[i:], start=i+1): 
                        self.active_tests[user.id]["wrong_answers"].append((j, rem_q["id"]))
                    break
                
                if q_view.value == q_data["correct"]:
                    self.active_tests[user.id]["score"] += 1
                    res_msg = await channel.send("✅ Correct!")
                else:
                    # Store tuple: (question_order, original_question_id)
                    self.active_tests[user.id]["wrong_answers"].append((i + 1, q_data["id"]))
                    correct_ans = q_data['options'][q_data['correct']]
                    res_msg = await channel.send(f"❌ Incorrect. The correct answer was **{q_data['correct']}**: {correct_ans}")
                
                self.active_tests[user.id]["messages"].append(res_msg)
                await asyncio.sleep(3)
            
            await self.finalize_test(interaction, self.active_tests[user.id])
     
        except Exception:
            print(f"--- CRITICAL ERROR IN TEST SESSION FOR {user.name} ---"); import traceback; traceback.print_exc()
            await channel.send(f"An unexpected error occurred for {user.mention}. The test has been aborted.")
        finally:
            if user.id in self.active_tests: del self.active_tests[user.id]

    async def finalize_test(self, interaction: discord.Interaction, test_data: dict):
        user = interaction.user
        channel = interaction.channel
        
        passed = test_data["score"] >= PASS_SCORE
        total_questions = test_data.get("total_questions", TEST_QUESTION_COUNT)
        recruiter_ping = f"<@&{RECRUITER_ROLE_ID}>"
        
        embed = discord.Embed(title="Written Test Results", color=discord.Color.green() if passed else discord.Color.red())
        embed.add_field(name="Examinee", value=user.mention, inline=False)
        embed.add_field(name="Score", value=f"{test_data['score']}/{total_questions}", inline=True)
        embed.add_field(name="Status", value="PASSED" if passed else "FAILED", inline=True)
       
        
        if test_data["wrong_answers"]:
            test_data["wrong_answers"].sort(key=lambda x: x[0])  # Sort by order
            embed.add_field(name="Incorrect Questions", value=", ".join([f"Q{order} (#{qid})" for order, qid in test_data["wrong_answers"]]), inline=False)

        await channel.send(content=recruiter_ping, embed=embed)

        written_test_role = interaction.guild.get_role(WRITTEN_TEST_ROLE_ID)
        if passed and written_test_role and written_test_role in user.roles:
            await user.remove_roles(written_test_role)
            # FOLLOW-UP PASS MESSAGE
            follow_msg = (
                f"Congratulations, {user.mention}! You have passed the written test. "
                "Your next step is to choose your callsign and please provide us 5 callsigns in priority order . "
                "between  ** 101 - 499 ** , A recruiter will assign you one of callsign shortly ."
            )
            await channel.send(follow_msg)
        elif not passed:
            # FAIL MESSAGE and retest prompt (recruiter will authorize)
            fail_msg = (
                f"Unfortunately, you did not meet the passing score. Please take some time to review the guides and discuss with a recruiter before attempting a retest. "
                "If you need help, ping a recruiter or request guidance."
            )
            await channel.send(fail_msg, view=AuthorizeRetestView(cog=self, trainee_id=user.id))
        
        # schedule cleanup in background
        async def cleanup_messages(messages, delay):
            await asyncio.sleep(delay)
            try:
                await channel.delete_messages(messages)
            except:
                pass

        asyncio.create_task(cleanup_messages(test_data["messages"], 300))

async def setup(bot: commands.Bot):
    if not hasattr(bot, 'if_api_manager'):
        print("ERROR: InfiniteFlightAPIManager is not attached to the bot. TrainingCogV2 not loaded.")
        return
    await bot.add_cog(TrainingCogV2(bot))
