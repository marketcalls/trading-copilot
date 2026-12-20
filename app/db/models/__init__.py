"""ORM models. Importing this package registers every table on Base.metadata."""

from app.db.models.app_setting import AppSetting
from app.db.models.indicator import Indicator
from app.db.models.ohlcv import FetchLog, OhlcvBar, OhlcvCoverage
from app.db.models.secret import Secret
from app.db.models.timeframe import Timeframe
from app.db.models.user import User

__all__ = [
    "AppSetting",
    "FetchLog",
    "Indicator",
    "OhlcvBar",
    "OhlcvCoverage",
    "Secret",
    "Timeframe",
    "User",
]
