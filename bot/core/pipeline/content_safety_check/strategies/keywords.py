import json
import re
from base64 import b64decode
from pathlib import Path

from bot.core import logger

from . import ContentSafetyStrategy


class KeywordsStrategy(ContentSafetyStrategy):
    def __init__(self, extra_keywords: list) -> None:
        self.keywords = []
        if extra_keywords is None:
            extra_keywords = []
        self.keywords.extend(extra_keywords)
        keywords_path = Path(__file__).parent / "unfit_words"
        if keywords_path.exists():
            try:
                with keywords_path.open("r", encoding="utf-8") as f:
                    self.keywords.extend(
                        json.loads(b64decode(f.read()).decode("utf-8"))["keywords"]
                    )
            except (OSError, ValueError, KeyError) as e:
                logger.error(f"Failed to load internal keyword list: {e}")
        if not self.keywords:
            logger.warning(
                "Keyword content-safety strategy is enabled but no keywords were loaded "
                "(no unfit_words file present and no extra_keywords configured); "
                "it will not block anything."
            )

    def check(self, content: str) -> tuple[bool, str]:
        for keyword in self.keywords:
            if re.search(keyword, content):
                return False, (
                    "Content safety check failed because a blocked keyword was matched."
                )
        return True, ""
