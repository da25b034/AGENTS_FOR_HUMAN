"""Model-backed agents make advisory proposals over validated route options."""
import json
import os
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, Field


class Proposal(BaseModel):
    option: int = Field(ge=1, le=12)


@dataclass(frozen=True)
class Agent:
    name: str
    objective: str

    def propose(self, options, quantity):
        model = os.getenv("RESCUE_AGENT_MODEL") or os.getenv("OLLAMA_MODEL")
        if not model:
            return None, "rules", "no planning model configured"
        messages = [
            {"role": "system", "content": self.objective + " Choose one supplied option. Return only a JSON object with its integer option. You can suggest a choice only."},
            {"role": "user", "content": json.dumps({"servings": quantity, "options": options})},
        ]
        url = os.getenv("RESCUE_AGENT_BASE_URL") or os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        key = os.getenv("RESCUE_AGENT_API_KEY")
        try:
            if key:
                response = httpx.post(url.rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {key}"}, timeout=4,
                    json={"model": model, "messages": messages, "temperature": 0,
                          "max_tokens": 128, "response_format": {"type": "json_object"}})
                response.raise_for_status()
                content = response.json()["choices"][0]["message"]["content"]
            else:
                response = httpx.post(url.rstrip("/") + "/api/chat", timeout=4,
                    json={"model": model, "messages": messages, "stream": False,
                          "format": Proposal.model_json_schema(),
                          "options": {"temperature": 0, "num_predict": 80}})
                response.raise_for_status()
                content = response.json()["message"]["content"]
            proposal = Proposal.model_validate_json(content, strict=True)
            if proposal.option <= len(options):
                return proposal.option - 1, "model", f"proposed option {proposal.option}"
            return None, "fallback", "proposal was outside the eligible shortlist"
        except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
            return None, "fallback", "model unavailable or returned an invalid proposal"


SUPERVISOR = Agent("Supervisor", "Coordinate a simulated rescue with insufficient single-route capacity. Choose whether to delegate a two-load split to Planning now or wait for capacity to change. Favor a feasible split when prompt rescue is possible.")
PLANNING = Agent("Planning agent", "For an initial rescue, balance shorter total travel with deadline slack.")
RECOVERY = Agent("Recovery agent", "After a rider failure, prioritize reaching the donor quickly and preserving deadline slack.")


def choose(candidates, quantity, recovery=False):
    agent = RECOVERY if recovery else PLANNING
    key = (lambda c: (c[4], c[1], c)) if recovery else None
    shortlist = sorted(candidates, key=key)[:12]
    options = [
        {"option": i, "pickup_minutes": pickup, "delivery_minutes": delivery, "slack_minutes": -margin}
        for i, (_, margin, _, _, pickup, delivery) in enumerate(shortlist, 1)
    ]
    index, mode, reason = agent.propose(options, quantity)
    return shortlist[index if index is not None else 0], agent.name, mode, reason
