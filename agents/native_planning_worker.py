"""One bounded RCA planning invocation in the WorkSwarm Python environment."""
import asyncio
import socket
import sys

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard, BaseAgent

from native_plan_transport import receive_frame, send_frame
from planning_agent import PlanningAgent


class HostModel:
    def __init__(self, stream):
        self.stream = stream

    def json_chat(self, messages, **kwargs):
        send_frame(self.stream, {"op": "model", "messages": messages})
        return receive_frame(self.stream)


class NativePlanningAgent(BaseAgent):
    def __init__(self, model):
        super().__init__(AgentCard(id="agenticsre-planner", name="AgenticSRE Planning Agent",
                                   description="Plan bounded read-only evidence collection"))
        self.planner = PlanningAgent(model, None)
        self.planner.bounded_plan = True

    def configure(self, config):
        self._config = config
        return self

    async def invoke(self, inputs, session=None):
        return self.planner.build_plan(**inputs)

    async def stream(self, inputs, session=None):
        yield await self.invoke(inputs, session)


async def main(stream):
    inputs = receive_frame(stream)
    await Runner.start()
    try:
        result = await Runner.run_agent(NativePlanningAgent(HostModel(stream)), inputs)
    finally:
        await Runner.stop()
    send_frame(stream, {"op": "result", "plan": result})


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as channel, channel.makefile("rwb") as stream:
        asyncio.run(main(stream))
