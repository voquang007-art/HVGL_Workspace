from pydantic import BaseModel
from dotenv import load_dotenv
import os

load_dotenv()

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_DB_PATH = os.path.join(PROJECT_ROOT, "instance", "qlcv.sqlite3")
DEFAULT_UPLOAD_DIR = os.path.join(PROJECT_ROOT, "instance", "uploads")

DEFAULT_DB_URL = f"sqlite:///{DEFAULT_DB_PATH.replace(os.sep, '/')}"


class Settings(BaseModel):
    APP_NAME: str = os.getenv("APP_NAME", "ỨNG DỤNG QUẢN LÝ, ĐIỀU HÀNH CÔNG VIỆC")
    COMPANY_NAME: str = os.getenv("COMPANY_NAME", "BỆNH VIỆN HÙNG VƯƠNG GIA LAI")
    SECRET_KEY: str = os.getenv("SECRET_KEY", "dev-secret-key-change-me")

    DATABASE_URL: str = os.getenv("DATABASE_URL", DEFAULT_DB_URL)
    UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", DEFAULT_UPLOAD_DIR)

    MAX_FILE_SIZE_MB: int = int(os.getenv("MAX_FILE_SIZE_MB", "50"))
    PORT: int = int(os.getenv("PORT", "5002"))

    SECRET_CODE_MANAGER: str = os.getenv("SECRET_CODE_MANAGER", "QL-2025")
    SECRET_CODE_COUNCIL: str = os.getenv("SECRET_CODE_COUNCIL", "HĐTV-2025")


settings = Settings()
