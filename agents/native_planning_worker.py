"""One bounded RCA agent invocation in the WorkSwarm Python environment."""
import asyncio
import socket
import sys

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard, BaseAgent

from native_plan_transport import receive_frame, send_frame
from planning_agent import PlanningAgent
from hypothesis_generation import propose_hypotheses


class HostModel:
    def __init__(self, stream):
        self.stream = stream

    def json_chat(self, messages, **kwargs):
        send_frame(self.stream, {"op": "model", "messages": messages})
        response = receive_frame(self.stream)
        if not response["ok"]:
            raise RuntimeError("Host model request failed")
        return response["value"]


class NativeRCAAgent(BaseAgent):
    def configure(self, config):
        self._config = config
        return self

    async def stream(self, inputs, session=None):
        yield await self.invoke(inputs, session)


class NativeHypothesisAgent(NativeRCAAgent):
    def __init__(self, model):
        super().__init__(AgentCard(id="agenticsre-hypothesis", name="AgenticSRE Hypothesis Agent",
                                   description="Generate initial root-cause candidates"))
        self.model = model

    async def invoke(self, inputs, session=None):
        try:
            return propose_hypotheses(self.model, **inputs)
        except RuntimeError:
            return {"hypotheses": []}


class NativePlanningAgent(NativeRCAAgent):
    def __init__(self, model):
        super().__init__(AgentCard(id="agenticsre-planner", name="AgenticSRE Planning Agent",
                                   description="Plan bounded read-only evidence collection"))
        self.planner = PlanningAgent(model, None)
        self.planner.bounded_plan = True

    async def invoke(self, inputs, session=None):
        return self.planner.build_plan(**inputs)


async def main(stream):
    request = receive_frame(stream)
    agent = {"planning": NativePlanningAgent, "hypothesis": NativeHypothesisAgent}[request["stage"]]
    await Runner.start()
    try:
        result = await Runner.run_agent(agent(HostModel(stream)), request["inputs"])
    finally:
        await Runner.stop()
    send_frame(stream, {"op": "result", "value": result})


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as channel, channel.makefile("rwb") as stream:
        asyncio.run(main(stream))
