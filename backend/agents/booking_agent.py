import re

from langchain_openai import AzureChatOpenAI
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from backend.utils.langfuse_compat import observe, langfuse_context
from backend.config import settings
from backend.tools.price_tools import calculate_price
from backend.utils.logger import logger


# ── Base LLM ──────────────────────────────────
_base_llm = AzureChatOpenAI(
    azure_deployment=settings.AZURE_OPENAI_DEPLOYMENT,
    azure_endpoint=settings.AZURE_OPENAI_ENDPOINT,
    api_key=settings.AZURE_OPENAI_KEY,
    api_version=settings.AZURE_OPENAI_API_VERSION,
    temperature=0,
)

# One LLM per step — all tool-calling steps use tool_choice="required"
_price_llm          = _base_llm.bind_tools([calculate_price], tool_choice="required")


# ── System Prompts ─────────────────────────────
_PRICE_PROMPT = """
You are the Booking Agent. The user has confirmed their booking.
Call calculate_price now using hotel_id, room_type, check_in, check_out, and guests
from the conversation history.
"""


def _extract_transaction_id(messages: list) -> str:
    """Pull TXN-XXXX out of the most recent process_payment tool result."""
    for msg in reversed(messages):
        content = getattr(msg, "content", "") or ""
        match = re.search(r"TXN-[A-F0-9]{12}", content)
        if match:
            return match.group(0)
    return "N/A"


def _build_payment_result_from_messages(messages: list) -> dict:
    """
    Reconstruct a payment_result dict from the tool message content so the
    evaluator has structured data without storing extra state.
    """
    result: dict = {}
    for msg in reversed(messages):
        content = getattr(msg, "content", "") or ""

        txn_match = re.search(r"TXN-[A-F0-9]{12}", content)
        if txn_match:
            result["transaction_id"] = txn_match.group(0)
            result["success"] = True

        amount_match = re.search(r"£([\d.]+)", content)
        if amount_match:
            result["amount"] = float(amount_match.group(1))

        currency_match = re.search(r"£[\d.]+ ([A-Z]{3})", content)
        if currency_match:
            result["currency"] = currency_match.group(1)

        card_match = re.search(r"\*{4}(\d{4})", content)
        if card_match:
            result["card_last4"] = card_match.group(1)

        if result.get("transaction_id"):
            break

    if not result:
        result = {"success": False}

    return result


@observe(name="booking_agent")
def run_booking_agent(state: dict) -> dict:
    booking_step = state.get("booking_step") or ""
    user_name    = state.get("user_name", "")
    user_email   = state.get("user_email", "")

    langfuse_context.update_current_observation(
        input={"booking_step": booking_step},
    )
    logger.info(f"🛎️ Booking Agent running | booking_step='{booking_step}'")

    # ── Step 1: Calculate price ────────────────────────────────────────────────
    if booking_step == "":
        messages = [SystemMessage(content=_PRICE_PROMPT)] + state["messages"]
        response = _price_llm.invoke(messages)
        logger.info(f"🛎️ Step 1 — calculate_price | tool_calls={getattr(response, 'tool_calls', None)}")
        langfuse_context.update_current_observation(
            output={"step": "calculate_price", "tool_calls": getattr(response, "tool_calls", [])}
        )
        return {"messages": [response], "booking_step": "price_shown"}

    # Stop before the legacy card-collection and booking steps until a
    # server-validated, card-free demo confirmation flow is available.
    if booking_step == "price_shown":
        latest = state["messages"][-1] if state.get("messages") else None
        quote = latest.content if isinstance(latest, ToolMessage) and isinstance(latest.content, str) else "No price quote is available."
        return {"messages": [AIMessage(content=quote + "\n\nThis is a demonstration. Payment and booking completion are temporarily disabled. Do not enter payment-card details.")], "booking_step": ""}

    return {"messages": [AIMessage(content="Payment and booking completion are temporarily disabled. Do not enter payment-card details.")], "booking_step": ""}
