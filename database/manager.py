import os
import logging
import aiomysql
import asyncio
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


class DatabaseManager:
    def __init__(self, bot, database_name=None, user=None, password=None):
        self.bot = bot
        self._pool = None 
        self._db_config = {
            "host": os.getenv("DB_HOST"),
            "user": user or os.getenv("DB_USER"),
            "password": password or os.getenv("DB_PASSWORD"),
            "db": database_name or os.getenv("DB_NAME"),
            "autocommit": True,
            "charset": "utf8mb4",
            "cursorclass": aiomysql.DictCursor
        }
        self._lock = asyncio.Lock()

    async def connect(self):
        """Establishes a connection pool to the MySQL database."""
        async with self._lock:
            if self._pool is None:
                try:
                    self._pool = await aiomysql.create_pool(
                        **self._db_config,
                        minsize=1,
                        maxsize=10,
                        connect_timeout=10 
                    )
                    print("MySQL connection pool created successfully!")
                except Exception as e:
                    print(f"CRITICAL: Failed to connect to MySQL: {e}")
                    self._pool = None

    async def close(self):
        """Closes the MySQL connection pool if it exists."""
        if self._pool:
            self._pool.close()
            await self._pool.wait_closed()
            print("MySQL connection pool closed.")
            self._pool = None
            
    async def _get_pool(self):
        """Gets the pool, connecting if it doesn't exist."""
        if self._pool is None:
            await self.connect()
        return self._pool

    async def _execute_query(
        self,
        query: str,
        args: tuple = None,
        fetch_type: str = 'none',
        raise_errors: bool = False,
    ):
        """
        The central workhorse method for all database operations.
        Includes reconnection and retry logic.
        fetch_type can be 'one', 'all', 'insert', or 'none'.
        """
        for attempt in range(2):
            try:
                pool = await self._get_pool()
                if not pool:
                    print("Error: Database pool is not available.")
                    if raise_errors:
                        raise RuntimeError("Database connection pool is unavailable.")
                    return None if fetch_type in ['one', 'insert'] else [] if fetch_type == 'all' else 0

                async with pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(query, args)
                        
                        if fetch_type == 'one':
                            return await cursor.fetchone()
                        elif fetch_type == 'all':
                            return await cursor.fetchall()
                        elif fetch_type == 'insert':
                            return cursor.lastrowid
                        else:
                            return cursor.rowcount

            except aiomysql.OperationalError as e:
                print(f"OperationalError on attempt {attempt + 1}: {e}. Query: {query}")
                if attempt == 0:
                    print("Closing stale pool and attempting to reconnect...")
                    await self.close()
                    await asyncio.sleep(1) 
                    continue 
                else:
                    print("Failed to execute query after reconnecting. The database might be down.")
                    if raise_errors:
                        raise
            except Exception as e:
                print(f"An unexpected database error occurred: {e} - Query: {query} Args: {args}")
                if raise_errors:
                    raise
                break
        
        return None if fetch_type in ['one', 'insert'] else [] if fetch_type == 'all' else 0

    async def fetch_one(self, query: str, args: tuple = None):
        """Executes a SELECT query and returns the first row."""
        return await self._execute_query(query, args, fetch_type='one')

    async def fetch_one_or_raise(self, query: str, args: tuple = None):
        """Fetches one row and propagates database errors to the caller."""
        return await self._execute_query(
            query,
            args,
            fetch_type='one',
            raise_errors=True,
        )

    async def fetch_all(self, query: str, args: tuple = None):
        """Executes a SELECT query and returns all rows."""
        return await self._execute_query(query, args, fetch_type='all')

    async def fetch_all_or_raise(self, query: str, args: tuple = None):
        """Fetches all rows and propagates database errors to the caller."""
        return await self._execute_query(
            query,
            args,
            fetch_type='all',
            raise_errors=True,
        )

    async def execute(self, query: str, args: tuple = None):
        """Executes an INSERT, UPDATE, or DELETE query and returns row count."""
        return await self._execute_query(query, args, fetch_type='none')

    async def execute_or_raise(self, query: str, args: tuple = None):
        """Execute a write query and propagate database errors to the caller."""
        return await self._execute_query(
            query,
            args,
            fetch_type='none',
            raise_errors=True,
        )

    async def execute_transaction_or_raise(self, statements):
        pool = await self._get_pool()
        if not pool:
            raise RuntimeError("Database connection pool is unavailable.")

        async with pool.acquire() as conn:
            await conn.begin()
            row_counts = []
            try:
                for index, statement in enumerate(statements):
                    query, args = statement[:2]
                    skip_without_previous_change = (
                        len(statement) > 2 and statement[2]
                    )
                    if (
                        skip_without_previous_change
                        and (index == 0 or row_counts[index - 1] == 0)
                    ):
                        row_counts.append(0)
                        continue
                    async with conn.cursor() as cursor:
                        await cursor.execute(query, args)
                        row_counts.append(cursor.rowcount)
                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    logger.exception("Could not roll back an Events transaction.")
                raise
        return row_counts

    async def insert(self, query: str, args: tuple = None):
        """Executes an INSERT query and returns the last inserted ID."""
        return await self._execute_query(query, args, fetch_type='insert')