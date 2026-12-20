"""ORM models. Importing this package registers every table on Base.metadata."""

from app.db.models.annotation import Annotation, AnnotationEvent
from app.db.models.app_setting import AppSetting
from app.db.models.attachment import Attachment, ImageReading
from app.db.models.chart import ChartIndicator, ChartState
from app.db.models.chat import ChatBlock, ChatMessage, ChatSession, ChatToolResult
from app.db.models.indicator import Indicator
from app.db.models.learning import (
    BestPractice,
    BestPracticeVersion,
    MemoryLink,
    Proposal,
    ReflectionRun,
    TurnMetric,
)
from app.db.models.lesson import Lesson, LessonAttachment, LessonItem
from app.db.models.llm import LlmModel, ModelUse
from app.db.models.ohlcv import FetchLog, OhlcvBar, OhlcvCoverage
from app.db.models.persona import Persona
from app.db.models.secret import Secret
from app.db.models.skill import (
    Skill,
    SkillBuilderRun,
    SkillExample,
    SkillTestRun,
    SkillVersion,
)
from app.db.models.symbol import Symbol
from app.db.models.timeframe import Timeframe
from app.db.models.user import User

__all__ = [
    "Annotation",
    "AnnotationEvent",
    "AppSetting",
    "Attachment",
    "BestPractice",
    "BestPracticeVersion",
    "ChartIndicator",
    "ChartState",
    "ChatBlock",
    "ChatMessage",
    "ChatSession",
    "ChatToolResult",
    "FetchLog",
    "ImageReading",
    "Indicator",
    "Lesson",
    "LessonAttachment",
    "LessonItem",
    "LlmModel",
    "MemoryLink",
    "ModelUse",
    "OhlcvBar",
    "OhlcvCoverage",
    "Persona",
    "Proposal",
    "ReflectionRun",
    "Secret",
    "Skill",
    "SkillBuilderRun",
    "SkillExample",
    "SkillTestRun",
    "SkillVersion",
    "Symbol",
    "Timeframe",
    "TurnMetric",
    "User",
]
