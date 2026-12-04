"""The specialised agents of the multi-agent workflow.

Each agent reads the shared state, does one job with its own model context, and returns the fields
it is responsible for. None of them decides by itself that a task is done.
"""

from devpilot.agents.coder import CodingAgent
from devpilot.agents.debugger import DebuggingAgent
from devpilot.agents.documenter import DocumentationAgent
from devpilot.agents.planner import PlanningAgent
from devpilot.agents.researcher import ResearchAgent
from devpilot.agents.reviewer import ReviewAgent
from devpilot.agents.supervisor import SupervisorAgent
from devpilot.agents.tester import TestingAgent

__all__ = [
    "CodingAgent",
    "DebuggingAgent",
    "DocumentationAgent",
    "PlanningAgent",
    "ResearchAgent",
    "ReviewAgent",
    "SupervisorAgent",
    "TestingAgent",
]
