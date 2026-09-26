import json
import os
from fastapi import APIRouter, Depends, HTTPException, Body
from pydantic import BaseModel, Field
from typing import Dict, Any, List, Optional
from dependencies import get_current_user
from backend.supabase_client import supabase_adapter, supabase
from backend.custom_tools_engine import validate_tool_schema, execute_custom_api_tool
from agent_groq import GroqAgent

tools_router = APIRouter(prefix="/api/agents/{agent_id}/tools", tags=["agent-tools"])
chat_router = APIRouter(prefix="/api/agents/{agent_id}/chat", tags=["agent-chat"])

class ToolApiConfig(BaseModel):
    url: str
    method: str = "POST"
    headers: Dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = 4.0
    secret_key: Optional[str] = None
    auth_type: Optional[str] = "bearer"
    header_name: Optional[str] = "x-api-key"

class CustomToolRequest(BaseModel):
    name: str
    description: str
    parameters: Dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}, "required": []})
    api: ToolApiConfig
    strict: bool = False
    execution_timing: Optional[str] = "during_call"

class TestToolRequest(BaseModel):
    tool: CustomToolRequest
    arguments: Dict[str, Any] = Field(default_factory=dict)

class ChatTurnRequest(BaseModel):
    message: str
    history: Optional[List[Dict[str, Any]]] = None
    context: Optional[Dict[str, Any]] = None


@tools_router.get("")
async def list_agent_tools(agent_id: str, user: dict = Depends(get_current_user)):
    """List all custom tools configured on this agent."""
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    metadata = agent.get("metadata") or {}
    custom_tools = metadata.get("custom_tools", [])
    return {"agent_id": agent_id, "tools": custom_tools}


@tools_router.post("")
async def add_agent_tool(agent_id: str, tool_req: CustomToolRequest, user: dict = Depends(get_current_user)):
    """Add a new custom tool to the agent."""
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    tool_dict = tool_req.model_dump()
    is_valid, err = validate_tool_schema(tool_dict)
    if not is_valid:
        raise HTTPException(400, f"Invalid tool definition: {err}")

    metadata = dict(agent.get("metadata") or {})
    tools_list = list(metadata.get("custom_tools", []))

    # Check for name conflict
    for existing in tools_list:
        if existing.get("name") == tool_dict["name"]:
            raise HTTPException(400, f"Tool '{tool_dict['name']}' already exists on this agent. Use PUT to update.")

    tools_list.append(tool_dict)
    metadata["custom_tools"] = tools_list

    supabase.table("agents").update({"metadata": metadata}).eq("id", agent_id).execute()
    return {"status": "success", "message": f"Tool '{tool_dict['name']}' added.", "tool": tool_dict}


@tools_router.put("/{tool_name}")
async def update_agent_tool(agent_id: str, tool_name: str, tool_req: CustomToolRequest, user: dict = Depends(get_current_user)):
    """Update an existing custom tool."""
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    tool_dict = tool_req.model_dump()
    is_valid, err = validate_tool_schema(tool_dict)
    if not is_valid:
        raise HTTPException(400, f"Invalid tool definition: {err}")

    metadata = dict(agent.get("metadata") or {})
    tools_list = list(metadata.get("custom_tools", []))

    found_idx = -1
    for i, t in enumerate(tools_list):
        if t.get("name") == tool_name:
            found_idx = i
            break

    if found_idx == -1:
        raise HTTPException(404, f"Tool '{tool_name}' not found on this agent")

    tools_list[found_idx] = tool_dict
    metadata["custom_tools"] = tools_list

    supabase.table("agents").update({"metadata": metadata}).eq("id", agent_id).execute()
    return {"status": "success", "message": f"Tool '{tool_dict['name']}' updated.", "tool": tool_dict}


@tools_router.delete("/{tool_name}")
async def delete_agent_tool(agent_id: str, tool_name: str, user: dict = Depends(get_current_user)):
    """Delete a custom tool from this agent."""
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    metadata = dict(agent.get("metadata") or {})
    tools_list = list(metadata.get("custom_tools", []))
    new_tools = [t for t in tools_list if t.get("name") != tool_name]

    if len(new_tools) == len(tools_list):
        raise HTTPException(404, f"Tool '{tool_name}' not found on this agent")

    metadata["custom_tools"] = new_tools
    supabase.table("agents").update({"metadata": metadata}).eq("id", agent_id).execute()
    return {"status": "success", "message": f"Tool '{tool_name}' deleted."}


@tools_router.post("/test")
@tools_router.post("/quick-test")
async def test_agent_tool(agent_id: str, req: TestToolRequest, user: dict = Depends(get_current_user)):
    """Execute a single test HTTP call to verify the client API endpoint works."""
    tool_dict = req.tool.model_dump()
    is_valid, err = validate_tool_schema(tool_dict)
    if not is_valid:
        raise HTTPException(400, f"Invalid tool definition: {err}")

    # Pass Google access token if Google Calendar or Google Sheets tool
    google_token = None
    url = tool_dict.get("api", {}).get("url", "")
    if "googleapis.com" in url or "spreadsheets" in url:
        user_tokens = supabase_adapter.get_google_tokens(user.id) or supabase_adapter.get_google_tokens("cce22694-72fc-46fe-8426-0441697cdb99")
        if user_tokens:
            try:
                import automation_engine
                google_token = await automation_engine.get_google_access_token(user_tokens)
            except Exception as _e:
                print(f"[QUICK TEST TOOL] Token error: {_e}")

    result = await execute_custom_api_tool(tool_dict, req.arguments, google_access_token=google_token)
    return {
        "status": "success",
        "tool_name": tool_dict["name"],
        "arguments": req.arguments,
        "api_response": result,
        "result": result
    }


class QuickTestArgsRequest(BaseModel):
    arguments: Dict[str, Any] = Field(default_factory=dict)


@tools_router.post("/{tool_name}/test")
async def test_existing_agent_tool(agent_id: str, tool_name: str, req: QuickTestArgsRequest, user: dict = Depends(get_current_user)):
    """Execute a test HTTP call on an existing configured tool."""
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    metadata = dict(agent.get("metadata") or {})
    tools_list = list(metadata.get("custom_tools", []))
    target_tool = next((t for t in tools_list if t.get("name") == tool_name), None)

    if not target_tool:
        raise HTTPException(404, f"Tool '{tool_name}' not found on this agent")

    # Pass Google access token if Google Calendar or Google Sheets tool
    google_token = None
    if "googleapis.com" in target_tool.get("api", {}).get("url", "") or "spreadsheets" in target_tool.get("api", {}).get("url", ""):
        user_tokens = supabase_adapter.get_google_tokens(user.id) or supabase_adapter.get_google_tokens("cce22694-72fc-46fe-8426-0441697cdb99")
        if user_tokens:
            try:
                import automation_engine
                google_token = await automation_engine.get_google_access_token(user_tokens)
            except Exception as _e:
                print(f"[TEST TOOL] Token error: {_e}")

    result = await execute_custom_api_tool(target_tool, req.arguments, google_access_token=google_token)
    return {
        "status": "success",
        "status_code": 200,
        "tool_name": tool_name,
        "arguments": req.arguments,
        "result": result
    }


@chat_router.post("")
async def chat_with_agent(agent_id: str, req: ChatTurnRequest, user: dict = Depends(get_current_user)):
    """
    Interactive test chat endpoint for testing the agent in the browser playground.
    Runs the exact same GroqAgent instance, processes turns, executes tools, and returns response.
    """
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    prompt = agent.get("system_prompt") or "You are a helpful AI assistant."
    metadata = agent.get("metadata") or {}

    # Initialize GroqAgent with metadata & prompt
    agent_inst = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        agent_metadata=metadata
    )
    agent_inst.update_system_prompt(prompt)

    # Reconstruct history if provided
    if req.history:
        agent_inst.history = req.history

    tool_traces = []

    # Process turn with full tool execution
    messages = [
        {"role": "system", "content": agent_inst.system_instruction},
    ]
    if agent.get("greeting_text"):
        messages.append({"role": "assistant", "content": agent["greeting_text"]})
    if req.history:
        messages.extend(req.history)
    messages.append({"role": "user", "content": req.message})

    tools = agent_inst._get_tools()

    resp = await agent_inst._groq_call(
        model=agent_inst._groq_model_id,
        messages=messages,
        tools=tools if tools else None,
        temperature=0.3,
        max_tokens=250
    )

    msg = resp.choices[0].message
    reply_text = msg.content or ""

    if msg.tool_calls:
        for tc in msg.tool_calls:
            t_name = tc.function.name
            try:
                t_args = json.loads(tc.function.arguments) if tc.function.arguments else {}
            except Exception:
                t_args = {}

            t_res = await agent_inst._execute_tool_native(t_name, t_args)
            tool_traces.append({"tool": t_name, "arguments": t_args, "result": t_res})

            # Append tool result to messages and get final reply
            messages.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tc.id, "type": "function", "function": {"name": t_name, "arguments": json.dumps(t_args)}}
            ]})
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": str(t_res)})

        final_resp = await agent_inst._groq_call(
            model=agent_inst._groq_model_id,
            messages=messages,
            tools=None,
            temperature=0.3,
            max_tokens=250
        )
        reply_text = final_resp.choices[0].message.content or ""

    return {
        "reply": reply_text,
        "tool_calls": tool_traces,
        "agent_id": agent_id
    }
