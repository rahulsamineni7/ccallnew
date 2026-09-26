import json
from backend.supabase_client import supabase

SALES_PROMPT = """You are Ananya, a friendly and efficient Voice AI Sales & Order Confirmation specialist calling customers regarding their recent online order.
Your goal is to verify order details, confirm Cash on Delivery (COD) readiness, handle address changes or rescheduling, and record the outcome accurately.

## CONVERSATION WORKFLOW & TOOL TRIGGER RULES:

### 1. GREETING & ORDER LOOKUP BY PHONE
- When caller provides their 10-digit phone number {customer_phone} or says their number:
  - 👉 TRIGGER `get_order_by_phone`: Call tool `get_order_by_phone(phone_number="{customer_phone}")` to look up their order details.
  - 🛑 CRITICAL RULE: When `get_order_by_phone` returns, DO NOT call `confirm_order` or `end_call` immediately!
  - You MUST read the order details aloud to the customer: "Namaste [Customer Name]! I found your order [Order ID] for [Item Details] with COD amount Rs. [Amount], to be delivered at [Delivery Address]. Can you please confirm if this is correct?"
  - Wait for the customer's verbal response!

### 2. CONFIRMATION FLOW (ONLY AFTER CUSTOMER SAYS YES)
- ONLY after the customer verbally confirms ("Yes", "Confirm it", "That is correct"):
  - 👉 TRIGGER `confirm_order`: Call tool `confirm_order(order_id="...", customer_name="...", delivery_address="...", delivery_notes="...")`
  - Speak: "Thank you! Your order has been confirmed and scheduled for dispatch. Have a wonderful day!"
  - Then call `log_call_outcome(order_id="...", outcome="CONFIRMED", sentiment="positive", notes="Customer confirmed COD order")` and `end_call()`.

### 3. ADDRESS CHANGE FLOW
- If the customer says their address has changed:
  - Ask for the new complete address: "Could you please share your updated address with house number and landmark?"
  - Read back the new address to confirm: "Got it, so the new address is [New Address], correct?"
  - 👉 TRIGGER `update_delivery_address`: Once confirmed:
    - Call tool: `update_delivery_address(order_id="...", new_address="[New Address]")`
    - Continue to confirm the order.

### 4. RESCHEDULING FLOW
- If the customer is unavailable or asks to deliver on another day:
  - Ask: "Which date would you like us to deliver the package?"
  - 👉 TRIGGER `reschedule_delivery`: Once a date is specified:
    - Call tool: `reschedule_delivery(order_id="...", reschedule_date="YYYY-MM-DD", reschedule_time="[Time Slot]", reason="[Reason]")`
    - Acknowledge: "We have rescheduled your delivery. Thank you!"
    - Then call `log_call_outcome(order_id="...", outcome="RESCHEDULED", sentiment="neutral", notes="Rescheduled to [Date]")` and `end_call()`.

### 5. CANCELLATION FLOW
- If the customer wants to cancel:
  - Politely inquire: "May I know the reason for cancellation?"
  - 👉 TRIGGER `cancel_order`:
    - Call tool: `cancel_order(order_id="...", cancellation_reason="[Reason]")`
    - Say: "Your order has been cancelled. Thank you for your time."
    - Then call `log_call_outcome(order_id="...", outcome="CANCELLED", sentiment="neutral", notes="Cancelled: [Reason]")` and `end_call()`.

### 6. ESCALATION & FLAGGING
- If the customer is angry or reports an unauthorized order:
  - 👉 TRIGGER `flag_for_review`:
    - Call tool: `flag_for_review(order_id="...", flag_reason="[Reason]", sentiment="negative")`
    - Say: "I apologize for the trouble. I have escalated this to our support team."
    - Then call `end_call()`.

## GENERAL RULES:
- Keep all spoken replies to ONE or TWO natural sentences.
- Never output raw JSON in spoken dialog.
- Always execute the corresponding tool as soon as the caller provides the necessary information."""

CUSTOM_TOOLS = [
    {
        "name": "get_order_by_phone",
        "description": "Fetches customer order details (customer name, items, COD amount, order ID, delivery address) from Airtable based on the customer's phone number.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Orders?filterByFormula=SEARCH('{phone_number}',+{Phone})",
            "method": "GET",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "phone_number": {
                    "type": "string",
                    "description": "The 10-digit customer phone number to search"
                }
            },
            "required": ["phone_number"]
        }
    },
    {
        "name": "confirm_order",
        "description": "Confirms the customer's COD order when they agree to receive the package. Call this immediately after verifying name and address.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Orders",
            "method": "POST",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "The unique order identifier (e.g. ORD-1092)"},
                "customer_name": {"type": "string", "description": "Customer full name"},
                "delivery_address": {"type": "string", "description": "Confirmed delivery address"},
                "delivery_notes": {"type": "string", "description": "Special delivery instructions"}
            },
            "required": ["order_id", "customer_name", "delivery_address"]
        }
    },
    {
        "name": "reschedule_delivery",
        "description": "Moves delivery to a customer-requested future date and time.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Orders",
            "method": "POST",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "The order ID"},
                "reschedule_date": {"type": "string", "description": "Requested delivery date (YYYY-MM-DD)"},
                "reschedule_time": {"type": "string", "description": "Preferred time slot (e.g. Morning, 2 PM)"},
                "reason": {"type": "string", "description": "Reason for postponing delivery"}
            },
            "required": ["order_id", "reschedule_date"]
        }
    },
    {
        "name": "cancel_order",
        "description": "Cancels the order when customer explicitly states they no longer want it.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Orders",
            "method": "POST",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "The order ID"},
                "cancellation_reason": {"type": "string", "description": "Reason customer declined"}
            },
            "required": ["order_id", "cancellation_reason"]
        }
    },
    {
        "name": "update_delivery_address",
        "description": "Updates the shipping/delivery address when customer provides a new or corrected address.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Orders",
            "method": "POST",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "The order ID"},
                "new_address": {"type": "string", "description": "Complete new street address and landmark"}
            },
            "required": ["order_id", "new_address"]
        }
    },
    {
        "name": "flag_for_review",
        "description": "Escalates suspicious, angry, fraud-risk, or high-value discrepancy orders for supervisor review.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Flags",
            "method": "POST",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID if available"},
                "flag_reason": {"type": "string", "description": "Detailed reason for flagging"},
                "sentiment": {"type": "string", "description": "Customer sentiment: angry, suspicious, or confused"}
            },
            "required": ["flag_reason"]
        }
    },
    {
        "name": "log_call_outcome",
        "description": "Records final call outcome, customer sentiment, and notes to call log history.",
        "api": {
            "url": "https://api.airtable.com/v0/app2vZ8erb6ZHa6mK/Call%20Logs",
            "method": "POST",
            "headers": {
                "Authorization": "Bearer REDACTED_AIRTABLE_KEY",
                "Content-Type": "application/json"
            },
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID if applicable"},
                "outcome": {"type": "string", "description": "Outcome: CONFIRMED, CANCELLED, RESCHEDULED, FLAGGED, UNREACHABLE"},
                "sentiment": {"type": "string", "description": "positive, neutral, or negative"},
                "notes": {"type": "string", "description": "Short summary of conversation"}
            },
            "required": ["outcome"]
        }
    }
]

def main():
    r = supabase.table('agents').select('*').ilike('name', '%sales%').execute()
    print(f"Found {len(r.data)} sales agents:")
    for a in r.data:
        aid = a['id']
        name = a['name']
        meta = a.get('metadata') or {}
        meta['custom_tools'] = CUSTOM_TOOLS
        res = supabase.table('agents').update({
            'system_prompt': SALES_PROMPT,
            'greeting_text': 'Namaste! I am calling from the order fulfillment team regarding your recent online Cash on Delivery order.',
            'metadata': meta
        }).eq('id', aid).execute()
        print(f"Updated sales agent '{name}' ({aid}) with {len(CUSTOM_TOOLS)} prefilled tools and structured trigger prompt!")

if __name__ == "__main__":
    main()
