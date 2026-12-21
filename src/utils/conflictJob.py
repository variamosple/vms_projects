import asyncio
from datetime import datetime

from src.db_connector import SessionLocal
from src.model.modelDAO import ProjectDao

CHECK_INTERVAL_SECONDS = 15 * 60  


async def run_conflict_auto_resolve_loop():
    while True:
        # A session of its own at each pass, closed even after an error
        # (closing it rolls back a failed transaction)
        db = SessionLocal()
        try:
            dao = ProjectDao(db)
            result = dao.auto_resolve_expired_conflicts()
            print(f"[{datetime.now()}] {result['message']}")
        except Exception as e:
            print("Error auto-resolving conflicts:", e)
        finally:
            db.close()

        await asyncio.sleep(CHECK_INTERVAL_SECONDS)