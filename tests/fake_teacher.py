"""
A fake of the LLM for tests of the micromodel's teacher.

Since the version 3.5 prompt pack the teacher sends the pack's teacher prompt
through AgenticAnalyzer._llm and reads {"right_decision", "missing",
"small_model_was_right", "why"}. Tests describe what the LLM "thinks" as
before ({"needs_clarification": bool, "missing": "what they do", ...}, an
{"error": "..."} dict, or an exception); TeacherLLM turns that into the reply.
"""
import json
import re
from types import SimpleNamespace


class TeacherLLM:
    """Mix-in for a fake analyzer with generate_clarifying_questions(prompt):
    adds the _llm call and fast_model the teacher now uses."""

    fast_model = "fake-model"

    async def _llm(self, **kwargs):
        # 1. The person's words, from the teacher prompt.
        content = kwargs["messages"][0]["content"]
        found = re.search(r'WHAT THE PERSON WROTE: """(.*?)"""', content, re.S)
        prompt = found.group(1) if found else content
        # 2. What the test says the LLM thinks (or the error it raises).
        verdict = await self.generate_clarifying_questions(prompt)
        if isinstance(verdict, dict) and verdict.get("error"):
            raise RuntimeError(verdict["error"])
        ask = bool(verdict.get("needs_clarification"))
        # 3. The reply in the teacher prompt's shape.
        reply = {"right_decision": "ask" if ask else "start",
                 "missing": verdict.get("missing", "what they do") if ask else "",
                 "small_model_was_right": True, "why": "fake"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(reply)))])
