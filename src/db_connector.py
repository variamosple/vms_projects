from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv
import os

load_dotenv()

# The settings come from the environment (compose on the server). No file is
# read: credentials.json was opened here without being used, and the service
# did not start without it.
user = os.getenv('VARIAMOS_MS_LANGUAGES_DB_USER', '')
password = os.getenv('VARIAMOS_MS_LANGUAGES_DB_PASSWORD', '')
database = os.getenv('VARIAMOS_MS_LANGUAGES_DB_DATABASE', '')
host = os.getenv('VARIAMOS_MS_LANGUAGES_DB_HOST', '')
port = os.getenv('VARIAMOS_MS_LANGUAGES_DB_PORT', '')

# Construye la URL de la base de datos
DATABASE_URL = f"postgresql://{user}:{password}@{host}:{port}/{database}"

# The engine connects on the first request, not when this module is imported
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db():
    """One session per request, closed at its end. After an error the
    transaction is rolled back, so that it never reaches another request."""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
