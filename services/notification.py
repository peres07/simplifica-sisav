import logging

from telegram import Bot

logger = logging.getLogger(__name__)

# Telegram message character limit
MAX_MSG_LEN = 4096


class NotificationService:
    """Formatted Telegram message dispatcher.

    All bot-to-user communication goes through this service so that
    formatting, splitting, and error handling are consistent.
    """

    def __init__(self, bot: Bot | None = None) -> None:
        self.bot = bot

    async def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str = "Markdown",
    ) -> None:
        """Send a plain or Markdown-formatted message.

        Silently handles API errors (network, rate-limit, etc.)
        so they don't propagate to the caller.
        """
        if self.bot is None:
            logger.error("Bot not initialized — cannot send message to %s", chat_id)
            return
        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
            )
        except Exception as exc:
            logger.error("Failed to send message to %s: %s", chat_id, exc)

    async def notify_changes(
        self, chat_id: int, changes: list[str]
    ) -> None:
        """Send grade change notifications, splitting if necessary."""
        if not changes:
            return

        logger.info(
            "Sending grade update to user %s (%d changes)",
            chat_id,
            len(changes),
        )
        header = "🔔 *Notas Atualizadas!*"
        parts = [header, ""]
        parts.extend(changes)
        msg = "\n\n".join(parts)

        if len(msg) <= MAX_MSG_LEN:
            await self.send_message(chat_id, msg)
        else:
            # Split into multiple messages at double-newline boundaries
            for chunk in _split_message(msg):
                await self.send_message(chat_id, chunk)

    async def send_all_grades(
        self,
        chat_id: int,
        grades: dict[str, dict[str, str]],
    ) -> None:
        """Send the full grade report for a user."""
        msg_parts: list[str] = ["📋 *Todas as Notas:*"]

        for subject, evals in grades.items():
            msg_parts.append(f"\n📚 *{subject}*")
            if evals:
                for eval_name, grade_val in evals.items():
                    msg_parts.append(f"  ▪️ {eval_name}: {grade_val}")
            else:
                msg_parts.append("  ▪️ Nenhuma nota registrada.")

        msg = "\n".join(msg_parts)

        if len(msg) <= MAX_MSG_LEN:
            await self.send_message(chat_id, msg)
        else:
            for chunk in _split_message(msg):
                await self.send_message(chat_id, chunk)


def _split_message(text: str, max_len: int = MAX_MSG_LEN) -> list[str]:
    """Split long messages at paragraph boundaries."""
    chunks: list[str] = []
    while len(text) > max_len:
        split_at = text.rfind("\n\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return chunks
