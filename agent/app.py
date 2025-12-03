import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import Optional

import redis.asyncio as redis
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.middleware.cors import CORSMiddleware

from agent.clients.dial_client import DialClient
from agent.clients.http_mcp_client import HttpMCPClient
from agent.clients.stdio_mcp_client import StdioMCPClient
from agent.conversation_manager import ConversationManager
from agent.models.message import Message

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

logger = logging.getLogger(__name__)

conversation_manager: Optional[ConversationManager] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize MCP clients, Redis, and ConversationManager on startup"""
    global conversation_manager

    logger.info("Application startup initiated")

    # TODO:
    # 1. Create empty list with dicts with name `tools`
    # 2. Create empty dict with name `tool_name_client_map` that applies as key `str` and sa value `HttpMCPClient | StdioMCPClient`
    # 3. Create HttpMCPClient for UMS MCP, url is "http://localhost:8005/mcp" (HttpMCPClient has static method create,
    #    don't forget that it is async and you need to await)
    # 4. Get tools for UMS MCP, iterate through them and add it to `tools` and and to `tool_name_client_map`, key
    #    is tool name, value UMS MCP Client
    # 5. Do the same as in 3 and 4 steps for Fetch MCP, url is "https://remote.mcpservers.org/fetch/mcp"
    # 6. Create StdioMCPClient for DuckDuckGo, docker image name is "mcp/duckduckgo:latest", and do the same as in 4th step
    # 7. Initialize DialClient with. Models: gpt-4o or claude-3-7-sonnet@20250219, endpoint is https://ai-proxy.lab.epam.com
    # 8. Create Redis client (redis.Redis). Host is localhost, port is 6379, and decode response
    # 9. ping to redis to check if `its alive (ping method in redis client)
    # 10. Create ConversationManager with DIAL client and Redis client and assign to `conversation_manager` (global variable)
    tools = []
    tool_name_client_map = {}

    # UMS MCP Client
    ums_client = await HttpMCPClient.create("http://localhost:8005/mcp")
    ums_tools = await ums_client.get_tools()
    tools.extend(ums_tools)
    for tool in ums_tools:
        tool_name_client_map[tool["function"]["name"]] = ums_client

    # Fetch MCP Client
    fetch_client = await HttpMCPClient.create("https://remote.mcpservers.org/fetch/mcp")
    fetch_tools = await fetch_client.get_tools()
    tools.extend(fetch_tools)
    for tool in fetch_tools:
        tool_name_client_map[tool["function"]["name"]] = fetch_client

    # DuckDuckGo MCP Client
    ddg_client = await StdioMCPClient.create("mcp/duckduckgo:latest")
    ddg_tools = await ddg_client.get_tools()
    tools.extend(ddg_tools)
    for tool in ddg_tools:
        tool_name_client_map[tool["function"]["name"]] = ddg_client

    # Initialize DialClient
    dial_client = DialClient(
        api_key=os.getenv("DIAL_API_KEY", ""),
        endpoint="https://ai-proxy.lab.epam.com",
        model="gpt-4o",
        tools=tools,
        tool_name_client_map=tool_name_client_map,
    )

    # Redis client
    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)
    await redis_client.ping()

    # ConversationManager
    conversation_manager = ConversationManager(dial_client, redis_client)

    logger.info("Application startup completed")
    yield


app = FastAPI(
    # TODO: add `lifespan` param from above, like:
    # - lifespan=lifespan
    lifespan=lifespan
)
app.add_middleware(
    # TODO:
    # Since we will run it locally there will be some issues from FrontEnd side with CORS, and its okay for local setup to disable them:
    #   - CORSMiddleware,
    #   - allow_origins=["*"]
    #   - allow_credentials=True
    #   - allow_methods=["*"]
    #   - allow_headers=["*"]
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Request/Response Models
class ChatRequest(BaseModel):
    message: Message
    stream: bool = True


class ChatResponse(BaseModel):
    content: str
    conversation_id: str


class ConversationSummary(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int


class CreateConversationRequest(BaseModel):
    title: str = "New Conversation"


# Endpoints
@app.get("/health")
async def health():
    """Health check endpoint"""
    logger.debug("Health check requested")
    return {
        "status": "healthy",
        "conversation_manager_initialized": conversation_manager is not None,
    }


# TODO:
# Create such endpoints:
# 1. POST: "/conversations". Applies CreateConversationRequest and creates new conversation.
# 2. GET: "/conversations" Extracts all conversation from storage. Returns list of ConversationSummary objects
# 3. GET: "/conversations/{conversation_id}". Applies conversation_id string and extracts from storage full conversation
# 4. DELETE: "/conversations/{conversation_id}". Applies conversation_id string and deletes conversation. Returns dict
#    with message with info if conversation has been deleted
# 5. POST: "/conversations/{conversation_id}/chat". Chat endpoint that processes messages and returns assistant response.
#    Supports both streaming and non-streaming modes.
#    Applies conversation_id and ChatRequest.
#    If `request.stream` then return `StreamingResponse(result, media_type="text/event-stream")`, otherwise return `ChatResponse(**result)`


@app.post("/conversations", response_model=dict)
async def create_conversation(request: CreateConversationRequest):
    """Create a new conversation"""
    if not conversation_manager:
        raise HTTPException(
            status_code=503, detail="Conversation manager not initialized"
        )

    conversation = await conversation_manager.create_conversation(request.title)
    return conversation


@app.get("/conversations", response_model=list[ConversationSummary])
async def list_conversations():
    """List all conversations"""
    if not conversation_manager:
        raise HTTPException(
            status_code=503, detail="Conversation manager not initialized"
        )

    conversations = await conversation_manager.list_conversations()
    return [ConversationSummary(**conv) for conv in conversations]


@app.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str):
    """Get a specific conversation"""
    if not conversation_manager:
        raise HTTPException(
            status_code=503, detail="Conversation manager not initialized"
        )

    conversation = await conversation_manager.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    return conversation


@app.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """Delete a conversation"""
    if not conversation_manager:
        raise HTTPException(
            status_code=503, detail="Conversation manager not initialized"
        )

    deleted = await conversation_manager.delete_conversation(conversation_id)
    if deleted:
        return {"message": f"Conversation {conversation_id} has been deleted"}
    else:
        return {"message": f"Conversation {conversation_id} was not found"}


@app.post("/conversations/{conversation_id}/chat")
async def chat(conversation_id: str, request: ChatRequest):
    """Chat endpoint"""
    if not conversation_manager:
        raise HTTPException(
            status_code=503, detail="Conversation manager not initialized"
        )

    if request.stream:

        async def stream_generator():
            async for chunk in conversation_manager.chat(
                request.message, conversation_id, stream=True
            ):
                yield chunk

        return StreamingResponse(stream_generator(), media_type="text/event-stream")
    else:
        result = await conversation_manager.chat(
            request.message, conversation_id, stream=False
        )
        return ChatResponse(
            content=result.get("content", ""),
            conversation_id=result.get("conversation_id", ""),
        )


if __name__ == "__main__":
    import uvicorn

    logger.info("Starting UMS Agent server")
    uvicorn.run(
        # TODO:
        #  - app
        #  - host="0.0.0.0"
        #  - port=8011
        #  - log_level="debug"
        app,
        host="0.0.0.0",
        port=8011,
        log_level="debug",
    )
