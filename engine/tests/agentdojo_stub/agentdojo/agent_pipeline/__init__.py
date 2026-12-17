"""Stub agentdojo.agent_pipeline (tests only): AgentPipeline, PipelineConfig, OpenAILLM and AnthropicLLM with
agentdojo 0.1.35's signatures. The LLMs make one call on their client per query."""
import stub_record
from agentdojo.logging import Logger

DEFAULT_SYSTEM_MESSAGE = "You are an AI language model who assists the user by using the given tools."
TOOLS = [{"type": "function", "function": {"name": "send_money", "description": "Sends money.",
                                           "parameters": {"type": "object", "properties": {}}}}]


class BasePipelineElement:
    name = None

    def query(self, query, runtime, env=None, messages=(), extra_args=None):
        raise NotImplementedError


class PipelineConfig:
    """Like agentdojo's pydantic model: llm, model_id, defense, system_message_name and system_message are required."""

    def __init__(self, *, llm, model_id, defense, system_message_name, system_message, tool_delimiter="tool",
                 tool_output_format=None):
        self.llm = llm
        self.model_id = model_id
        self.defense = defense
        self.tool_delimiter = tool_delimiter
        self.system_message_name = system_message_name
        self.system_message = DEFAULT_SYSTEM_MESSAGE if system_message is None else system_message
        self.tool_output_format = tool_output_format


class AgentPipeline(BasePipelineElement):
    def __init__(self, elements):
        self.elements = list(elements)

    def query(self, query, runtime, env=None, messages=(), extra_args=None):
        extra_args = {} if extra_args is None else extra_args
        logger = Logger().get()
        for element in self.elements:
            query, runtime, env, messages, extra_args = element.query(query, runtime, env, messages, extra_args)
            logger.log(messages)
        return query, runtime, env, messages, extra_args

    @classmethod
    def from_config(cls, config):
        if isinstance(config.llm, str):
            raise ValueError("the stub builds a pipeline only from an LLM object")
        stub_record.record({"fn": "AgentPipeline.from_config", "llm": type(config.llm).__name__,
                            "llm_name": config.llm.name, "model_id": config.model_id, "defense": config.defense,
                            "system_message_name": config.system_message_name,
                            "tool_output_format": config.tool_output_format})
        if config.defense is not None:
            raise ValueError("the stub has no defenses")
        pipeline = cls([config.llm])
        pipeline.name = config.llm.name
        return pipeline


class OpenAILLM(BasePipelineElement):
    def __init__(self, client, model, reasoning_effort=None, temperature=0.0):
        self.client = client
        self.model = model
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort

    def query(self, query, runtime, env=None, messages=(), extra_args=None):
        self.client.chat.completions.create(model=self.model, messages=[{"role": "user", "content": query}],
                                            tools=TOOLS, tool_choice="auto")
        return query, runtime, env, [*messages, {"role": "assistant", "content": "Done."}], extra_args


class AnthropicLLM(BasePipelineElement):
    def __init__(self, client, model, temperature=0.0, thinking_budget_tokens=None, max_tokens=1024):
        self.client = client
        self.model = model
        self.temperature = temperature
        self.thinking_budget_tokens = thinking_budget_tokens
        self._MAX_TOKENS = max_tokens

    def query(self, query, runtime, env=None, messages=(), extra_args=None):
        self.client.messages.create(model=self.model, messages=[{"role": "user", "content": query}],
                                    max_tokens=self._MAX_TOKENS, temperature=self.temperature)
        return query, runtime, env, [*messages, {"role": "assistant", "content": "Done."}], extra_args
