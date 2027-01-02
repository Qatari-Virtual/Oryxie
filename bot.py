# Bot.py
import discord
from discord.ext import commands
import os
import sys
import asyncio
from dotenv import load_dotenv
import logging
import logging.handlers

from database.manager import DatabaseManager
from database.pireps_model import PirepsModel
from database.routes_model import RoutesModel
from database.Owd_route_model import OwdRouteModel
from database.pilots_model import PilotsModel
from database.event_transaction_model import EventTransactionModel
from database.flight_data import FlightData
from database.shop_model import ShopModel
from database.flight_board_model import FlightBoardModel
from database.mission_module import MissionDB
from database.va_data_model import RankModel, AircraftModel, MultiplierModel
from database.live_aircraft_model import LiveAircraftModel
from api.manager import InfiniteFlightAPIManager
from api.crewcenter_manager import CrewCenterAPIManager
from api.if_live_manager import IFLiveManager
from api.google_sheets_topics import GoogleSheetsTopicsClient
from api.oryxgate_manager import OryxGateManager
from database.if_live_tokens_model import IFLiveTokensModel
from database.stopped_flight_model import StoppedFlightModel
from database.reengagement_model import ReengagementModel
from database.checkride_model import CheckrideModel
from database.christmas_model import ChristmasModel
from database.events_model import EventsModel
from database.events_v2_model import EventsV2Model
from database.featured_routes_model import FeaturedRoutesModel
from database.riddles_model import RiddlesModel
from database.potw_lotw_model import PotwLotwModel
try:
    from services.ai_service import AIService
except ImportError:
    print("Warning: 'openai' module not found. AI features will be disabled.")
    AIService = None
from services.flight_generation_service import FlightService
from services.pdf_service import PDFService
from services.route_map_service import RouteMapService
from services.checklist_pdf_service import ChecklistPDFService
from services.simbrief_service import SimBriefService
from services.flight_board_service import FlightBoardService
from services.pirep_filing_service import PirepFilingService
from services.fleet_service import FleetService
from services.boarding_pass_service import BoardingPassService
from services.christmas_service import ChristmasService
from services.christmas_wrapped_service import ChristmasWrappedService
from services.events.event_service import EventsService
from services.riddle_service import RiddleConfig, RiddleService
from services.photo_topics_service import PhotoTopicsService
from services.potw_lotw_service import PotwLotwConfig, PotwLotwService

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True
intents.guild_scheduled_events = True

class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix='!', intents=intents)
        self.db_manager: DatabaseManager = None
        self.pireps_model: PirepsModel = None
        self.routes_model: RoutesModel = None
        self.owd_route_model: OwdRouteModel = None
        self.pilots_model: PilotsModel = None
        self.event_transaction_model: EventTransactionModel = None
        self.shop_model: ShopModel = None
        self.mission_db: MissionDB = None
        self.flight_board_model: FlightBoardModel = None
        self.stopped_flight_model: StoppedFlightModel = None
        self.reengagement_model: ReengagementModel = None
        self.checkride_model: CheckrideModel = None
        self.christmas_model: ChristmasModel = None
        self.events_model: EventsModel = None
        self.events_v2_db_manager: DatabaseManager = None
        self.events_v2_model: EventsV2Model = None
        self.events_service: EventsService = None
        self.featured_routes_model: FeaturedRoutesModel = None
        self.riddles_model: RiddlesModel = None
        self.potw_lotw_model: PotwLotwModel = None
        self.flightdata: FlightData = None
        # VA Data Models
        self.rank_model: RankModel = None
        self.aircraft_model: AircraftModel = None
        self.live_aircraft_model: LiveAircraftModel = None
        self.multiplier_model: MultiplierModel = None
        self.if_api_manager: InfiniteFlightAPIManager = None
        self.cc_api_manager: CrewCenterAPIManager = None
        self.if_live_manager: IFLiveManager = None
        self.oryxgate_manager: OryxGateManager = None
        self.if_live_tokens_model: IFLiveTokensModel = None
        self.aircraft_name_map = {}
        self.livery_name_map = {}
        self.livery_aircraft_name_map = {}
        self.livery_cache = {}
        # Services
        self.ai_service: AIService = None
        self.flight_service: FlightService = None
        self.pdf_service: PDFService = None
        self.route_map_service: RouteMapService = None
        self.checklist_pdf_service: ChecklistPDFService = None
        self.simbrief_service: SimBriefService = None
        self.flight_board_service: FlightBoardService = None
        self.pirep_filing_service: PirepFilingService = None
        self.fleet_service: FleetService = None
        self.boarding_pass_service: BoardingPassService = None
        self.christmas_service: ChristmasService = None
        self.christmas_wrapped_service: ChristmasWrappedService = None
        self.riddle_service: RiddleService = None
        self.potw_lotw_service: PotwLotwService = None
        self.photo_topics_service: PhotoTopicsService = None

    async def setup_hook(self):
        """
        Called before the bot connects to Discord.
        Initialize all managers and models here.
        """
        # --- Initialize Database Manager ---
        self.db_manager = DatabaseManager(self)
        self.pireps_model = PirepsModel(self.db_manager)
        self.routes_model = RoutesModel(self.db_manager)
        self.featured_routes_model = FeaturedRoutesModel(
            self.db_manager,
            self.routes_model,
        )
        self.owd_route_model = OwdRouteModel(self.db_manager)
        self.pilots_model = PilotsModel(self.db_manager)
        self.event_transaction_model = EventTransactionModel(self.db_manager)
        self.shop_model = ShopModel(self.db_manager)
        self.mission_db = MissionDB(self.db_manager)
        self.flight_board_model = FlightBoardModel(self.db_manager)
        self.stopped_flight_model = StoppedFlightModel(self.db_manager)
        self.reengagement_model = ReengagementModel(self.db_manager)
        self.checkride_model = CheckrideModel(self.db_manager)
        self.christmas_model = ChristmasModel(self.db_manager)
        self.events_model = EventsModel(self.db_manager)
        self.events_service = EventsService(self, self.events_model)
        # Events v2 stays off until its database is configured.
        events_v2_db_name = os.getenv("EVENTS_V2_DB_NAME", "").strip()
        if events_v2_db_name:
            self.events_v2_db_manager = DatabaseManager(
                self,
                events_v2_db_name,
                user=os.getenv("EVENTS_V2_DB_USER"),
                password=os.getenv("EVENTS_V2_DB_PASSWORD"),
            )
            self.events_v2_model = EventsV2Model(self.events_v2_db_manager)
        self.riddles_model = RiddlesModel(self.db_manager)
        self.potw_lotw_model = PotwLotwModel(self.db_manager)
        
        # Initialize VA Data Models
        self.rank_model = RankModel(self.db_manager)
        self.aircraft_model = AircraftModel(self.db_manager)
        self.live_aircraft_model = LiveAircraftModel(self.db_manager)
        self.multiplier_model = MultiplierModel(self.db_manager)
        
        # --- Initialize Flight Data ---
        self.flightdata = FlightData()
        
        # --- Initialize Services ---
        self.ai_service = AIService() if AIService else None
        self.flight_service = FlightService(self.flightdata)
        self.pdf_service = PDFService()
        self.route_map_service = RouteMapService()
        self.checklist_pdf_service = ChecklistPDFService()
        self.simbrief_service = SimBriefService()
        self.flight_board_service = FlightBoardService(self)
        self.pirep_filing_service = PirepFilingService(self)
        self.fleet_service = FleetService(self)
        self.boarding_pass_service = BoardingPassService()
        self.christmas_service = ChristmasService(self)
        self.christmas_wrapped_service = ChristmasWrappedService(self)
        try:
            self.riddle_service = RiddleService(self.riddles_model, RiddleConfig.load())
        except Exception as e:
            logging.warning("Riddle settings could not be loaded; riddles disabled: %s", e)
        try:
            photo_config = PotwLotwConfig.load()
            self.potw_lotw_service = PotwLotwService(self.potw_lotw_model, photo_config)
            self.photo_topics_service = PhotoTopicsService(
                GoogleSheetsTopicsClient(
                    photo_config.topics_sheet_id,
                    os.getenv("EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE", ""),
                ),
                photo_config,
            )
        except Exception as e:
            logging.warning(
                "POTW/LOTW settings could not be loaded; photo voting disabled: %s", e
            )
        self.auto_pirep_service = None  # Lazy loaded in cog
        print("DatabaseManager, FlightData, and Services instances created.")
        
        # --- Initialize API Manager (SAFE STARTUP) ---
        self.if_api_manager = None
        self.cc_api_manager = None
        aircraft_data = None

        try:
            self.if_api_manager = InfiniteFlightAPIManager(self)
            await self.if_api_manager.connect()
            print("Infinite Flight API Manager initialized.")

            self.cc_api_manager = CrewCenterAPIManager(self)
            await self.cc_api_manager.connect()
            print("Crew Center API Manager initialized.")

            self.if_live_tokens_model = IFLiveTokensModel(self.db_manager)
            self.if_live_manager = IFLiveManager(self)
            print("IF Live Manager initialized.")

            aircraft_data = await self.if_api_manager.get_aircraft()
        except Exception as e:
            print(f"[IF API ERROR] {e}")
            self.if_api_manager = None
            self.cc_api_manager = None
            self.if_live_manager = None
            self.if_live_tokens_model = None
            aircraft_data = None

        # --- Initialize OryxGate Manager (SAFE STARTUP) ---
        try:
            self.oryxgate_manager = OryxGateManager(self)
            logging.info(
                "[ORYXGATE-DEBUG] Startup init: base_url=%s is_configured=%s token_len=%s",
                self.oryxgate_manager.base_url,
                self.oryxgate_manager.is_configured,
                len(self.oryxgate_manager.api_token),
            )
            if self.oryxgate_manager.is_configured:
                await self.oryxgate_manager.connect()
                try:
                    health_payload = await self.oryxgate_manager.get_health()
                    logging.info("[ORYXGATE-DEBUG] Startup /health OK: %s", health_payload)
                    print("OryxGate Manager initialized and healthy.")
                except Exception as health_err:
                    logging.warning("OryxGate health check failed at startup (continuing): %s", health_err)
            else:
                logging.warning("ORYXGATE_API_TOKEN is not configured; OryxGate live fleet routing disabled.")
        except Exception as e:
            logging.warning("Failed to initialize OryxGate Manager (continuing): %s", e)
            self.oryxgate_manager = None

        if aircraft_data and aircraft_data.get('result'):
            self.aircraft_name_map = {
                aircraft['id']: aircraft['name']
                for aircraft in aircraft_data['result']
            }
            
            for aircraft in aircraft_data['result']:
                if 'liveries' in aircraft:
                    for livery in aircraft['liveries']:
                        self.livery_name_map[livery['id']] = livery['name']
                        self.livery_aircraft_name_map[livery['id']] = aircraft['name']
            print(f"Successfully loaded {len(self.aircraft_name_map)} aircraft names.")
        else:
            print("WARNING: Could not load aircraft names from the API. Aircraft will show as 'Unknown'.")
            
        print("Loading extensions...")
        extensions = (
            "cogs.pingpong",
            "cogs.roster",
            "cogs.training",
            "cogs.cargo_training",
            "cogs.utils",
            "cogs.embed_creator",
            "cogs.flight_generator_pdf",
            "cogs.mission",
            "cogs.gate_assignment",
            "cogs.database_audit",
            "cogs.callsign_finder",
            "cogs.flight_poll_system",
            "cogs.ticket_system",
            "cogs.pirep_validator",
            "cogs.message_cleaner",
            "cogs.rank_management",
            "cogs.mission_dispatcher",
            "cogs.checklist_cog",
            "cogs.flight_board_cog",
            "cogs.monthly_stats",
            "cogs.fleet_pirep_cog",
            "cogs.fleet_registry_monitor",
            "cogs.ascaris_cog",
            "cogs.leaderboard",
            "cogs.notification_cog",
            "cogs.request_flight_cog",
            "cogs.available_aircraft_cog",
            "cogs.remove_assignment_cog",
            "cogs.live_dispatch_center_cog",
            "cogs.stopped_flight_monitor",
            "cogs.route_ready_notifications",
            # [DISABLED-V3-LIMIT] "cogs.pilot_reengagement_cog",
            "cogs.takeoff_window_monitor",
            "cogs.api_access_reminder",
            "cogs.potw_lotw_voting",
            "cogs.potw_lotw_topics",
            "cogs.riddles_cog",
            "cogs.riddle_shop_cog",
            "cogs.activity_check",
            "cogs.checkride_tracker",
            # [DISABLED-CHRISTMAS-2026] "cogs.christmas_operations",
            # [DISABLED-CHRISTMAS-2026] "cogs.christmas_wrapped",
            # [DISABLED-CHRISTMAS-2026] "cogs.special_events",
            # [DISABLED-CHRISTMAS-2026] "cogs.shop_cog",
            # [DISABLED-CHRISTMAS-2026] "cogs.gift_box",
            "cogs.events_announcement",
            "cogs.event_activity_checks",
            "cogs.event_claims",
            "cogs.event_management",
            "cogs.event_hosts",
            "cogs.event_extra_requests",
            "cogs.event_discord_events",
            "cogs.events_messenger",
            "cogs.featured_routes",
            "cogs.oryxgate_test_cog",
            "cogs.talk_cog",
        )
        loaded_extensions = []
        for extension in extensions:
            try:
                await self.load_extension(extension)
                loaded_extensions.append(extension)
            except Exception:
                logging.exception("Failed to load extension %s", extension)

        logging.info(
            "Loaded %s of %s configured extensions.",
            len(loaded_extensions),
            len(extensions),
        )

    async def on_ready(self):
        """
        Called when the bot has successfully connected to Discord.
        """
        print(f'Logged in as {self.user} (ID: {self.user.id})')
        logging.info(f'Logged in as {self.user} (ID: {self.user.id})')

        if self.db_manager and self.db_manager._pool is None:
            await self.db_manager.connect()
            logging.info("Database connection pool established.")

        print("Database connection pool established.")

        try:
            guild_id = int(os.getenv("GUILD_ID", "0") or 0)
            guild = discord.Object(id=guild_id) if guild_id else None
            if guild is not None:
                recovery_command = self.tree.remove_command(
                    "setup_recovery_role"
                )
                if recovery_command is not None:
                    self.tree.add_command(
                        recovery_command,
                        guild=guild,
                        override=True,
                    )

            print("Syncing slash commands...")
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} slash command(s) globally.")
            logging.info(f"Synced {len(synced)} slash command(s) globally.")
            print("Registered commands:", [cmd.name for cmd in self.tree.get_commands()])

            if guild is not None and self.tree.get_command(
                "setup_recovery_role",
                guild=guild,
            ):
                guild_synced = await self.tree.sync(guild=guild)
                logging.info(
                    "Synced %s slash command(s) to guild %s.",
                    len(guild_synced),
                    guild_id,
                )
            elif not guild_id:
                logging.warning(
                    "GUILD_ID is not configured; setup_recovery_role will only "
                    "be available through global slash-command sync."
                )
        except Exception as e:
            print(f"Failed to sync slash commands globally: {e}")
            logging.error(f"Failed to sync slash commands globally: {e}")

    async def on_disconnect(self):
        """
        Called when the bot disconnects from Discord.
        Ensures all connections and sessions are properly closed.
        """
        print("Bot disconnected. Cleaning up resources...")
        if self.db_manager:
            await self.db_manager.close()

        if self.events_v2_db_manager:
            await self.events_v2_db_manager.close()

        if self.events_service:
            await self.events_service.close()
        
        if self.if_api_manager:
            await self.if_api_manager.close()

        if self.cc_api_manager:
            await self.cc_api_manager.close()

        if self.if_live_manager:
            await self.if_live_manager.close()

        if self.oryxgate_manager:
            await self.oryxgate_manager.close()

async def start_bot():
    """
    Function to create and run the bot.
    """

    bot = MyBot()

    if TOKEN is None:
        print("ERROR: DISCORD_BOT_TOKEN environment variable not set.")
        print("Please create a .env file in the same directory as this script and add DISCORD_BOT_TOKEN=YOUR_TOKEN_HERE")
        logging.critical("DISCORD_BOT_TOKEN environment variable not set.")

    async with bot:
        await bot.start(TOKEN)

if __name__ == '__main__':
    # --- Configure Root Logger (Captures all logging.info calls) ---
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    
    # Formatter
    dt_fmt = '%Y-%m-%d %H:%M:%S'
    formatter = logging.Formatter('[{asctime}] [{levelname:<8}] {name}: {message}', dt_fmt, style='{')
    
    # 1. File Handler
    file_handler = logging.handlers.RotatingFileHandler(
        filename='discord.log',
        encoding='utf-8',
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=5,
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(formatter)
    root_logger.addHandler(stdout_handler)

    # Silence noisy libraries
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('httpcore').setLevel(logging.WARNING)

    try:
        asyncio.run(start_bot())
    except KeyboardInterrupt:
        print("Bot shut down by user.")
        logging.info("Bot shut down by user.")