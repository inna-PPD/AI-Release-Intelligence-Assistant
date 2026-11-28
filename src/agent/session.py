"""Сесія розмови з агентом: короткострокова пам'ять + уроки з відгуків + оцінка відповіді користувачем."""

from dataclasses import dataclass, field

from src.agent.loop import Agent, AgentResult
from src.agent.memory import Conversation, FeedbackStore


@dataclass
class ChatSession:
    agent: Agent
    conversation: Conversation
    feedback: FeedbackStore
    last: AgentResult | None = None
    results: list[AgentResult] = field(default_factory=list)

    def ask(self, question: str) -> AgentResult:
        memory = self.feedback.memory_block(question)
        res = self.agent.run(question, history=self.conversation.history(), user_text=self.conversation.user_text(),
                             memory=memory)
        res.meta["memory"] = {"history_messages": len(self.conversation.turns), "summary": bool(self.conversation.summary),
                              "compactions": self.conversation.compactions, "lessons": memory.count("\n- ") if memory else 0}
        self.conversation.add(question, res.answer)
        self.last = res
        self.results.append(res)
        return res

    def rate(self, rating: str, correction: str | None = None, scope: str = "question") -> dict:
        if self.last is None:
            raise ValueError("ще немає відповіді, яку можна оцінити")
        return self.feedback.add(rating, self.last.question, self.last.answer, correction, scope)
