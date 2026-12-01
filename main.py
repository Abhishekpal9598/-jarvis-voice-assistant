
import asyncio
import traceback
import os
import logging

from dotenv import load_dotenv
from videosdk.agents import (
    Agent,
    AgentSession,
    Pipeline,
    JobContext,
    RoomOptions,
    WorkerJob,
    Options,
)
from videosdk.agents.plugins import GeminiRealtime, GeminiLiveConfig

logging.basicConfig(level=logging.INFO)

load_dotenv()


class MyVoiceAgent(Agent):
    def __init__(self):
        super().__init__(
            instructions=(
                "You are a helpful AI assistant that answers phone calls. "
                "Keep your responses concise, friendly, and conversational. "
                "Follow the user's language instead of forcing English: respond in clear, "
                "natural Indian English when the user speaks English, and respond naturally "
                "in Hindi or Hinglish when the user speaks Hindi or Hinglish."
            )
        )

    async def on_enter(self) -> None:
        await self.session.say(
            "Hello! I'm your real-time assistant. How can I help you today?"
        )

    async def on_exit(self) -> None:
        await self.session.say(
            "Goodbye! It was great talking with you!"
        )


async def start_session(context: JobContext):
    model = GeminiRealtime(
        model="gemini-3.1-flash-live-preview",
        api_key=os.getenv("GOOGLE_API_KEY"),
        config=GeminiLiveConfig(
            voice="Kore",
            language_code="en-IN",
            response_modalities=["AUDIO"],
        ),
    )

    pipeline = Pipeline(llm=model)
    session = AgentSession(
        agent=MyVoiceAgent(),
        pipeline=pipeline,
    )

    await session.start(
        wait_for_participant=True,
        run_until_shutdown=True,
    )


def make_context() -> JobContext:
    room_options = RoomOptions()
    return JobContext(room_options=room_options)


if __name__ == "__main__":
    try:
        options = Options(
            agent_id="MyTelephonyAgent",
            register=True,
            max_processes=10,
            host="localhost",
            port=8081,
        )

        job = WorkerJob(
            entrypoint=start_session,
            jobctx=make_context,
            options=options,
        )

        asyncio.set_event_loop(asyncio.new_event_loop())
        job.start()

    except Exception:
        traceback.print_exc()
