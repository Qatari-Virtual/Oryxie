# Oryxie Proposals: Entertainment Weekly Riddles & POTW/LOTW Voting Automation

> **Status:** Proposal / Pending Approval from **Ayush** & **Bumy**  
> **Note:** No implementation code has been written for these two proposals yet. Once approved, Claude can implement directly from the workflows and technical specifications below.

---

## Plain-English Summary (Quick Read)

### 1. Entertainment Weekly Riddles & Riddle Shop
Every **Sunday**, Oryxie automatically posts a new riddle in the entertainment channel. Pilots click a **"Submit Answer"** button, which opens a pop-up box (modal) so their guesses stay private and don't spoil the chat.
- **Points:** 1st correct = **100 pts**, 2nd = **70 pts**, 3rd = **40 pts**, 4th = **10 pts**, and **5th+ = 5 pts** (participation), plus a **streak bonus %** for consecutive weekly solves.
- **Saturday:** Oryxie announces the results, locks the riddle button so it shows as **Previous Riddle / Disabled (Results Announced)**, and waits for Sunday's new riddle to repeat the loop.
- **Riddle Shop:** A separate shop where pilots spend riddle points on rewards (**5 Hours**, **10 Hours**, **3x Multiplier**, and a **Special Riddle Solver Role**).

### 2. POTW & LOTW Automated Photo Voting
Instead of staff manually forwarding every submission from `#potw-and-lotw-submissions` into staff threads, counting ❤️ reactions by hand, and re-posting the Top 3:
- If there are **3 or fewer** submissions by **Saturday 0600Z**, Oryxie skips staff voting and posts them straight to public voting.
- If there are **more than 3** submissions, Oryxie creates a thread (`# <Nth> Week of <Month>`) under the POTW and LOTW staff-server channels, posts all qualifying entries with **Discord Buttons** (each staff member can pick up to 3), and checks the tally after **30 minutes**.
- If there is a tie (or not enough votes yet), Oryxie posts a **non-pinging** message saying it is waiting **15 more minutes** and re-checks every **15 minutes** until a clear Top 3 is ready.
- Once Top 3 are chosen, Oryxie posts them to the public POTW/LOTW voting channels with the exact announcement format and **1-vote-per-member Discord Buttons** (which also keep a full vote record).

---

## Proposal 1: Oryxie Entertainment Weekly Riddles & Riddle Shop

### 1.1 Weekly Loop & User Workflow

```
[Sunday] Bot posts new Weekly Riddle embed + "Submit Answer" button
   │
   ▼
[Sun–Fri] Pilots click "Submit Answer" ──► Discord Modal opens (private input)
   │                                           │
   │                                           ▼
   │                                    Normalized answer check
   │                                    ├─ Wrong: Ephemeral feedback + cooldown
   │                                    └─ Correct: Award 100 / 70 / 40 / 10 / 5 pts + streak bonus %
   ▼
[Saturday] Bot announces results + winners
   │       Updates original riddle embed: "Previous Riddle / Disabled (Results Announced)"
   │       Disables "Submit Answer" button
   ▼
[Next Sunday] Loop repeats with next queued riddle
```

### 1.2 Point Rewards, Streak Bonus & Shop Economy

**Point Rewards per Riddle (1 riddle/week):**
| Placement | Base Points |
| :--- | :--- |
| 1st Correct | 100 |
| 2nd Correct | 70 |
| 3rd Correct | 40 |
| 4th Correct | 10 |
| 5th+ Correct (Participation) | 5 |

**Streak Bonus (%):**
- Solving riddles on consecutive weeks builds a **weekly streak** and grants a percentage bonus on that week's earned points:
  - Suggested curve: **+10% per consecutive week** after Week 1, capped at **+50%** (at a 5+ week streak).
  - Example: 1st place (`100 pts`) on a 3-week streak (`+20%`) = **`120 pts`**; 5th+ participation (`5 pts`) on a 5-week streak (`+50%`) = **`8 pts`** (rounded).
  - Missing a week resets the streak to `0`.

**Updated Shop Prices & Economy:**
| Item | Price Range (Suggested) | Time at 100 pts/wk (no streak) | Time at 40 pts/wk (no streak) |
| :--- | :--- | :--- | :--- |
| **5 Hours** | 250–300 pts (e.g., **275**) | ~3 weeks | ~7 weeks |
| **10 Hours** | 450–550 pts (e.g., **500**) | 5 weeks | ~12–13 weeks |
| **3x Multiplier** | 650–800 pts (e.g., **750**) | ~7–8 weeks | ~19 weeks |
| **Riddle Solver Role** | **1,000 pts** | 10 weeks | 25 weeks |

> **Why this works:** Lowering the shop prices into the `250–1,000` range while adding **5 pts participation** and a **streak bonus %** keeps pilots engaged every week—even if they aren't 1st—while still keeping the **Riddle Solver Role** (`1,000 pts`) as a meaningful multi-week achievement.

### 1.3 Technical Architecture & Implementation Plan (For Claude)

> **Layer Rules (`AGENTS.md`):**
> - **Cog (`cogs/riddles_cog.py`):** Discord UI (persistent button + modal, embeds, slash commands, `@tasks.loop` with `try...except` & `cog_unload()`). No raw SQL.
> - **Service (`services/riddle_service.py`):** Answer normalization/matching, rank calculation, cooldown checks, shop purchase validation. Framework-independent.
> - **Model (`database/riddles_model.py`):** Parameterized `%s` MySQL queries via `DatabaseManager`.
> - **Database Schema:** Oryxie does **not** run `CREATE`/`ALTER`/`DELETE` in code. Provide the SQL below to the CEO to execute in MySQL before enabling the cog.

#### Proposed MySQL Tables (For CEO Execution)
1. `riddles_pool` — `id`, `question`, `answer_canonical`, `answer_aliases_json`, `difficulty`, `status` (`queued` / `active` / `closed`), `posted_message_id`, `posted_channel_id`, `posted_at`, `closed_at`, `created_by`.
2. `riddle_submissions` — `id`, `riddle_id`, `discord_id`, `pilot_id`, `submitted_answer`, `is_correct`, `placement` (1..N or NULL), `points_awarded`, `submitted_at`. (Unique index on `(riddle_id, discord_id, is_correct)` or app-level guard so a user cannot score twice on the same riddle.)
3. `riddle_points_ledger` — `id`, `discord_id`, `delta`, `reason`, `riddle_id`, `purchase_id`, `created_at` (append-only audit log; balance = `SUM(delta)`).
4. `riddle_shop_purchases` — `id`, `discord_id`, `item_key`, `cost`, `status` (`pending` / `fulfilled`), `created_at`, `fulfilled_by`.

#### Key Edge Cases to Handle
- **Bot Restart Persistence:** Register a persistent `discord.ui.View(timeout=None)` with a fixed `custom_id` (e.g., `riddle:submit_answer`) in `bot.py` / `cog_load` so older active riddle buttons keep working after restarts.
- **Race Conditions on 1st/2nd/3rd/4th:** Determine placement atomically inside a DB transaction or `asyncio.Lock` per `riddle_id` so two simultaneous correct answers don't both receive 1st place.
- **Answer Matching:** Lowercase, strip punctuation/articles (`a`, `an`, `the`), whitespace normalization, plus support for multiple accepted aliases per riddle.
- **Anti-Spam Cooldown:** e.g., 30–60 second cooldown between wrong guesses per user.
- **Config Storage:** Put channel IDs, role IDs, Sunday/Saturday UTC schedule times, and shop catalog in an existing config pattern (or a dedicated section in existing JSON/cog constants — no `.env` changes required).

---

## Proposal 2: POTW & LOTW Message Cog + Automated Photo Voting

### 2.1 Message Cog Updates (`cogs/potw_lotw_message.py`)
*(Channel routing fix already applied on `dev`; additional voting automation to be added after approval.)*
- **Auto-detect month:** Uses UTC month automatically (and can optionally detect end-of-month rollover if the selected week belongs to next month).
- **Optional `channel` override:**
  - `LOTW` defaults to channel `1207938859292434473` even when the command is run elsewhere.
  - `POTW` defaults to channel `1197457653799059536` even when the command is run elsewhere.
  - Stored in existing cog config (no `.env` edits needed).

### 2.2 End-to-End Photo Voting Workflow

```
[Weekly Announcement Posted]
   │  Pilots submit photos/landings in #potw-and-lotw-submissions
   ▼
[Saturday 0600Z Cutoff]
   │  Bot gathers qualifying submissions for the week's topic
   │  (enforces max 1 submission per user per category)
   │
   ├──► Count <= 3 ──► Skip Staff Voting ──► Go directly to [Public Voting]
   │
   └──► Count > 3  ──► [Staff Voting]
                         ├─ Create thread "# <Nth> Week of <Month>"
                         │  under Staff POTW channel & Staff LOTW channel
                         ├─ Post each submission with numbered Discord Button
                         ├─ Ping @Staff: "vote 3 of them to go for pilot voting
                         │  please choose only 3" (button enforces max 3/staff)
                         │
                         ▼
                       [Wait 30 mins] ──► Check Top 3
                         ├─ Clear Top 3 (no 3rd-place tie) ──► [Public Voting]
                         └─ Tie / Incomplete ──► Post non-pinging message:
                                                 "Waiting 15 more mins..."
                                                 Re-check every 15 mins until resolved
                                                       │
                                                       ▼
                                                 [Public Voting]
                                                 ├─ Post Top 3 in public POTW/LOTW channels
                                                 │  using exact "Time To Vote!" format
                                                 ├─ Attach Discord Buttons (1 vote per member)
                                                 └─ Keep full vote record in DB
```

### 2.3 Exact Public Voting Format
```text
Time To Vote! 

Hey @Entertainment 

Thank you to all participants in this week's POTW. 

The top 3 have been chosen and it is now in your hands.

You can vote by clicking the button for the picture you like.

📢 : Each member can only vote on ONE picture.
```
*(Adapted automatically for `POTW` vs `LOTW`.)*

### 2.4 Technical Architecture & Implementation Plan (For Claude)

- **Cog (`cogs/potw_lotw_voting.py` or extending `cogs/potw_lotw_message.py`):**
  - Listen/collect attachments/links in `#potw-and-lotw-submissions` (or scan channel history since the weekly announcement timestamp at Saturday 0600Z).
  - Create staff-server threads named `<Nth> Week of <Month>` under the configured POTW and LOTW staff channels.
  - Persistent Discord Button views for **Staff Voting** (max 3 selections per staff member, toggleable) and **Public Voting** (max 1 selection per member, toggleable).
  - `@tasks.loop` (or scheduled check) at `T+30m` after staff voting starts, then every `15m` if tied — posting **without pings** (`discord.AllowedMentions.none()`).
- **Service (`services/potw_lotw_service.py`):**
  - Submission deduplication (1 per user per week per category), vote tallying, tie detection at rank 3 (`count_at_rank_3 == count_at_rank_4`), and winner calculation.
- **Model (`database/potw_lotw_model.py`):**
  - Persist weekly rounds, submissions, staff votes, and public votes in MySQL so bot restarts never lose vote counts.

---

## Approval Checklist for Ayush & Bumy

Before Claude begins implementation, please confirm:
1. **Riddle Shop Pricing & Streak %:** Confirm exact prices within the updated ranges (`5 Hours`: `250–300`, `10 Hours`: `450–550`, `3x Multiplier`: `650–800`, `Riddle Solver Role`: `1,000`) and confirm the streak bonus % curve (e.g., `+10%` per consecutive week, capped at `+50%`).
2. **Riddle Channel & Schedule:** Exact Discord channel ID for posting riddles, exact UTC time on Sunday (post) and Saturday (results), and whether `Riddle Solver Role` already exists (Role ID).
3. **POTW/LOTW Channel IDs Needed:**
   - Staff server **POTW** parent channel ID (for creating weekly threads)
   - Staff server **LOTW** parent channel ID (for creating weekly threads)
   - Public **POTW voting** channel ID
   - Public **LOTW voting** channel ID
4. **Public Voting Close Time:** Day/time in UTC when public voting closes and the final winner is announced (e.g., Sunday 0600Z or 1200Z).
